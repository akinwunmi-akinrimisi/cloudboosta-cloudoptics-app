// Test helper: the shapes of the Task 27 responses (PR #192), as the web declares them in deploy.ts,
// for `mismatch` (captureShape.ts). The API's captures and the demo's answers are both checked
// against them. Not imported by the app.
import type { Shape } from './captureShape'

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
