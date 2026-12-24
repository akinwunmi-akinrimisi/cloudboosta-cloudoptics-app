// Test helper: the shapes of the Task 27 responses (PR #192), as the web declares them in deploy.ts,
// for `mismatch` (captureShape.ts). The API's captures and the demo's answers are both checked
// against them. Not imported by the app.
import type { Shape } from './captureShape'
import { HttpApi } from './http'

export const RANGE: Shape = { p10: 'string', p50: 'string', p90: 'string' }
export const RANGE_OR_NULL: Shape = { either: ['null', RANGE] }
export const PAYBACK: Shape = { either: ['null', { p10: 'string|null', p50: 'string|null', p90: 'string|null' }, { p10: 'string|null', p50: 'string|null', p90: 'string|null', shareNever: 'string' }] }
export const GATE: Shape = { status: { oneOf: ['passed', 'failed', 'not_judged'] }, epsPct: 'string|null', message: 'string' }
export const STATUS: Shape = { oneOf: ['recommended', 'listed', 'blocked', 'couldnt_check', 'couldnt_price'] }
export const CONFIDENCE: Shape = { oneOf: ['high', 'medium', 'low', null] }
export const EFFORT: Shape = { either: ['null', ['number']] }
export const PILLAR: Shape = { pillar: 'string', effect: { oneOf: ['better', 'same', 'worse'] }, reason: 'string' }
export const WA: Shape = { id: 'string', title: 'string', url: 'string' }
export const SOURCE: Shape = { title: 'string', url: 'string', readOn: 'string' }

export const MOVE: Shape = {
  itemId: 'string',
  moveId: 'string',
  title: 'string',
  status: STATUS,
  reason: 'string|null',
  fix: { oneOf: ['update_access', 'answer_q5', 'answer_q6', 'raise_limit', 'day_rate', null] },
  saving: RANGE_OR_NULL,
  oneOff: RANGE_OR_NULL,
  payback: PAYBACK,
  effortDays: EFFORT,
  confidence: CONFIDENCE,
  pillars: [PILLAR],
  waIds: [WA],
  steps: ['string'],
  iac: 'string|null',
  rollback: ['string'],
  sources: [SOURCE],
  beforeYouMove: ['string'],
  done: 'boolean',
  requested: 'boolean',
}
export const MOVES: Shape = {
  reportId: 'string',
  createdAt: 'string',
  gate: GATE,
  workloads: [{ workloadId: 'string', label: 'string', moves: [MOVE] }],
  totals: { either: ['null', { tuneSaving: RANGE, presentMonthUsd: 'string', afterTune: RANGE }] },
}
export const OPTION_ROW: Shape = {
  itemId: 'string',
  optionId: 'string',
  title: 'string',
  moveId: 'string|null',
  variant: 'string|null',
  status: STATUS,
  review: { oneOf: ['pending', 'approved', 'rejected', null] },
  listMonthUsd: 'string|null',
  effectiveMonthUsd: 'string|null',
  saving: RANGE_OR_NULL,
  oneOff: RANGE_OR_NULL,
  payback: PAYBACK,
  effortDays: EFFORT,
  confidence: CONFIDENCE,
  reason: 'string|null',
  beforeYouMove: ['string'],
}
export const OPTIONS: Shape = {
  reportId: 'string',
  gate: GATE,
  workloads: [{ workloadId: 'string', label: 'string', tunedPresentMonthUsd: 'string|null', options: [OPTION_ROW] }],
  known: [{ title: 'string', whyNot: 'string' }],
}
export const OPTION_DETAIL: Shape = {
  row: OPTION_ROW,
  moveId: 'string|null',
  pillars: [PILLAR],
  waIds: [WA],
  steps: ['string'],
  iac: 'string|null',
  rollback: ['string'],
  sources: [SOURCE],
  beforeYouMove: ['string'],
  vetoes: [{ vetoId: 'string', outcome: 'string', reason: 'string' }],
  stranded: { either: ['null', { monthUsd: 'string', totalUsd: 'string' }] },
  migration: { either: ['null', { effortDays: ['number'], dualRunDays: ['number'] }] },
}
export const BREAK_EVEN: Shape = {
  points: [{ k: 'number', present: RANGE, alt: RANGE }],
  crossings: [{ k: 'number', altCheaperAbove: 'boolean' }],
  alwaysCheaper: { oneOf: ['alt', 'present', null] },
  vetoed: [{ kLo: 'number', kHi: 'number', vetoId: 'string', reason: 'string' }],
  today: 'number',
  range12w: { either: ['null', ['number']] },
  trend6m: 'number|null',
}
export const REPORT: Shape = {
  reportId: 'string',
  createdAt: 'string',
  sections: { summary: 'string', howItRuns: 'string', tune: 'string', otherWays: 'string', couldntSee: 'string', appendix: 'string' },
  narrativeSource: { '*': { oneOf: ['template', 'llm'] } },
  modelId: 'string|null',
  wordingNote: 'string|null',
  couldntSee: [{ key: 'string', item: 'string' }],
  rangeLegend: 'string',
  legend: [{ label: 'string', name: 'string' }],
  diagramLink: 'string|null',
}
export const REVIEW_SUMMARY = {
  reviewId: 'string',
  workspaceName: 'string',
  applicationName: 'string',
  workloadId: 'string',
  workloadLabel: 'string',
  optionId: 'string',
  optionTitle: 'string',
  variant: 'string|null',
  itemId: 'string',
  createdAt: 'string',
} satisfies Shape
export const REVIEW_DETAIL: Shape = {
  ...REVIEW_SUMMARY,
  status: { oneOf: ['pending', 'approved', 'rejected', 'superseded'] },
  reportId: 'string|null',
  current: 'boolean',
  decidedByEmail: 'string|null',
  decidedAt: 'string|null',
  note: 'string|null',
  gate: GATE,
  // The planner's whole option: the page reads these fields, the rest is staff detail.
  option: {
    either: [
      'null',
      {
        optionId: 'string',
        variant: 'string|null',
        status: 'string',
        listMonthUsd: 'string|null',
        effectiveMonthUsd: 'string|null',
        saving: RANGE_OR_NULL,
        oneOff: RANGE_OR_NULL,
        effortDays: { either: ['null', ['string']] },
        confidence: 'string|null',
        beforeYouMove: ['string'],
        '*': 'any',
      },
    ],
  },
  profile: 'object|null',
  facts: 'object',
  narrative: { '*': 'string' },
}

/** The daily drift check (PR #193 `GET …/drift`). */
export const DRIFT: Shape = {
  workloads: [{ workloadId: 'string', optionId: 'string', state: { oneOf: ['clear', 'watching', 'crossed'] }, sinceDate: 'string', marginPct: 'string|null' }],
}

// --- The API's own error bodies, read 24 Dec 2026 ----------------------------------------------
// Problem details (apps/api main.py `_problem`, RFC 9457) for an HTTPException, and the bare
// `{"detail": …}` every S5b route answers while deployment advice is off (deploy_routes
// `not_available()`). PR #199 adds the build request's 409 and 404 (deploy_routes, report/copy.py).

const problem = (status: number, title: string) => ({ type: 'about:blank', title, status, instance: '/v1/tenants/t/map/applications/g/options/w/o' })

export const API_ERROR = {
  adviceOff: [404, { detail: 'Not available for this workspace.' }],
  reportNotYet: [404, problem(404, 'Report not found')],
  groupGone: [404, problem(404, 'Group not found')],
  optionGone: [404, problem(404, 'Option not found')],
  workloadGone: [404, problem(404, 'Workload not found')],
  itemGone: [404, problem(404, 'Item not found')],
  buildRejected: [409, problem(409, "Cloudboosta reviewed this and doesn't recommend it, so we won't build it.")],
  // TODO(#199): #199 round 3's 409 for an option the drift check withdrew; its code and text are
  // the peer's to confirm (this stands in for them, as screenWords.ts ASK_REFUSED does).
  buildWithdrawn: [409, { ...problem(409, 'This option was withdrawn.'), code: 'BUILD_WITHDRAWN' }],
} as const satisfies Record<string, readonly [number, object]>

/** What the screens get for one of those bodies: the error the real HTTP client throws for it. */
export async function httpError([status, body]: readonly [number, object]): Promise<unknown> {
  const real = globalThis.fetch
  globalThis.fetch = async () => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
  try {
    return await new HttpApi('/api').getOptionDetail('t', 'g', 'w', 'o', null).then(
      () => null,
      (e: unknown) => e,
    )
  } finally {
    globalThis.fetch = real
  }
}
