// Sample data for the staff design-partner pages (PRD v2 stage 3c; ADR-034). The workspaces are
// made up; the demo remembers what staff add, remove and write, so the pages can be tried. The
// shapes are the API's (partners.test.ts checks them against the API's captures).

import type {
  ConnectStatus,
  CouldntCheckReason,
  GateVerdict,
  PartnerActionKey,
  PartnerActions,
  PartnerAnswer,
  PartnerConnect,
  PartnerDetail,
  PartnerGate,
  PartnerList,
  PartnerRow,
  PartnerStepKey,
  PartnerSteps,
} from './partners'
import { ANSWER_MAX_CHARS } from './partners'
import { ApiError } from './types'

/** The six questions, numbered as the API's (partner_questions.QUESTIONS; the test pins them). */
export const DEMO_QUESTIONS: Record<number, string> = {
  1: "What rate did your bank or card charge on last month's cloud bill, and do you know it?",
  2: 'Are you on startup credits? When do they end, and what will the first real bill be?',
  3: 'Has a cloud charge ever been declined, or hit a card limit?',
  4: 'Would you give a second read-only role that sees settings (not data) for a cost-per-application map?',
  5: "Does the CBN rule on payment data, or Kenya's transfer guidance, affect where you host?",
  6: 'What would you pay a month, in naira, and how would you prefer to pay?',
}

const WINDOW_SECONDS = 900
const STAFF_EMAIL = 'you@example.com'

interface DemoAnswer {
  answer: string
  recordedByEmail: string
  recordedAt: string
}

/** What the demo remembers about the programme. */
export interface DemoPartnerState {
  removed: string[]
  added: Record<string, { name: string; addedAt: string }>
  /** Staff's answers; null where a sample answer was cleared. */
  answers: Record<string, Record<number, DemoAnswer | null>>
}

export const emptyPartnerState = (): DemoPartnerState => ({ removed: [], added: {}, answers: {} })

const step = (eventId: number, at: string) => ({ eventId, at })
const measure = (...auditIds: number[]) => ({ count: auditIds.length, auditIds })
const noActions = (): PartnerActions => ({
  recommendationsActedOn: measure(),
  recommendationsDismissed: measure(),
  budgetsCreated: measure(),
  alertSettingsChanged: measure(),
  exportsMade: measure(),
  reportsSent: measure(),
})
const noSteps = (): PartnerSteps => ({ workspaceCreated: null, connectStarted: null, connected: null, firstCosts: null, firstRecommendation: null })

function connect(
  status: ConnectStatus,
  o: { reason?: CouldntCheckReason; seconds?: number; start?: [string, string]; end?: [string, string] } = {},
): PartnerConnect {
  return {
    status,
    reason: o.reason ?? null,
    seconds: o.seconds ?? null,
    startedAt: o.start?.[1] ?? null,
    startUserId: o.start?.[0] ?? null,
    connectedAt: o.end?.[1] ?? null,
    endRunId: o.end?.[0] ?? null,
  }
}

type Sample = Omit<PartnerRow, 'answered'>

const SAMPLES: Sample[] = [
  {
    workspaceId: '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a01',
    workspaceName: 'Kola Pay',
    addedAt: '2026-12-01T10:00:00Z',
    addedByEmail: 'reviewer@example.com',
    steps: {
      workspaceCreated: step(101, '2026-12-01T09:00:00Z'),
      connectStarted: step(102, '2026-12-01T09:02:00Z'),
      connected: step(103, '2026-12-01T09:09:00Z'),
      firstCosts: step(104, '2026-12-02T03:00:00Z'),
      firstRecommendation: step(105, '2026-12-01T09:20:00Z'),
    },
    connect: connect('within', {
      seconds: 540,
      start: ['0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7b01', '2026-12-01T09:00:00Z'],
      end: ['0193f0a2-7000-7c11-8d2e-000000000001', '2026-12-01T09:09:00Z'],
    }),
    actions: { ...noActions(), recommendationsActedOn: measure(2201, 2207), budgetsCreated: measure(2203), exportsMade: measure(2210) },
    lastAction: { auditId: 2210, at: '2026-12-20T14:05:00Z' },
  },
  {
    workspaceId: '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a02',
    workspaceName: 'Lagos Grocers',
    addedAt: '2026-12-02T10:00:00Z',
    addedByEmail: 'reviewer@example.com',
    steps: {
      ...noSteps(),
      workspaceCreated: step(201, '2026-12-02T08:00:00Z'),
      connectStarted: step(202, '2026-12-02T08:05:00Z'),
      connected: step(203, '2026-12-02T08:40:00Z'),
    },
    connect: connect('later', {
      seconds: 2400,
      start: ['0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7b02', '2026-12-02T08:00:00Z'],
      end: ['0193f0a2-7000-7c11-8d2e-000000000002', '2026-12-02T08:40:00Z'],
    }),
    actions: { ...noActions(), alertSettingsChanged: measure(3105) },
    lastAction: { auditId: 3105, at: '2026-12-10T09:30:00Z' },
  },
  {
    workspaceId: '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a03',
    workspaceName: 'Ikeja Freight',
    addedAt: '2026-12-04T10:00:00Z',
    addedByEmail: 'reviewer@example.com',
    steps: { ...noSteps(), workspaceCreated: step(301, '2026-12-04T07:00:00Z') },
    connect: connect('not_connected', { start: ['0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7b03', '2026-12-04T07:00:00Z'] }),
    actions: noActions(),
    lastAction: null,
  },
  {
    workspaceId: '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a04',
    workspaceName: 'Abuja Health',
    addedAt: '2026-12-05T10:00:00Z',
    addedByEmail: 'reviewer@example.com',
    steps: { ...noSteps(), connected: step(403, '2026-12-05T12:00:00Z') },
    connect: connect('couldnt_check', { reason: 'no_start_record' }),
    actions: noActions(),
    lastAction: null,
  },
  {
    workspaceId: '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a05',
    workspaceName: 'Yaba Studio',
    addedAt: '2026-12-06T10:00:00Z',
    addedByEmail: null,
    steps: { ...noSteps(), workspaceCreated: step(501, '2026-12-06T08:00:00Z'), connected: step(503, '2026-12-06T08:12:00Z') },
    connect: connect('other_cloud', { start: ['0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7b05', '2026-12-06T08:00:00Z'] }),
    actions: { ...noActions(), budgetsCreated: measure(5102) },
    lastAction: { auditId: 5102, at: '2026-12-07T10:00:00Z' },
  },
]

/** The samples' answers, by workspace and question number. */
const SAMPLE_ANSWERS: Record<string, Record<number, DemoAnswer>> = {
  '0193f0a2-6c1e-7b42-9a1d-2f5c8e4b7a01': {
    2: { answer: 'Credits end in March. First real bill about USD 900.', recordedByEmail: 'reviewer@example.com', recordedAt: '2026-12-03T11:00:00Z' },
    6: { answer: 'Monthly by bank transfer.', recordedByEmail: 'reviewer@example.com', recordedAt: '2026-12-03T11:05:00Z' },
  },
}

/** The workspaces staff can add in the demo: the samples, and the demo's own workspaces. */
export interface DemoWorkspace {
  id: string
  name: string
}

function answersOf(id: string, state: DemoPartnerState): Record<number, DemoAnswer> {
  const merged = { ...(SAMPLE_ANSWERS[id] ?? {}), ...(state.answers[id] ?? {}) }
  return Object.fromEntries(Object.entries(merged).filter((e): e is [string, DemoAnswer] => e[1] !== null))
}

function rows(state: DemoPartnerState): PartnerRow[] {
  const samples: PartnerRow[] = SAMPLES.filter((s) => !state.removed.includes(s.workspaceId)).map((s) => ({
    ...structuredClone(s),
    answered: 0,
  }))
  // A workspace added in the demo has no sample history: no first-time steps, so couldn't check.
  const added: PartnerRow[] = Object.entries(state.added).map(([id, a]) => ({
    workspaceId: id,
    workspaceName: a.name,
    addedAt: a.addedAt,
    addedByEmail: STAFF_EMAIL,
    steps: noSteps(),
    connect: connect('couldnt_check', { reason: 'no_start_record' }),
    actions: noActions(),
    lastAction: null,
    answered: 0,
  }))
  return [...samples, ...added]
    .map((r) => ({ ...r, answered: Object.keys(answersOf(r.workspaceId, state)).length }))
    .sort((a, b) => a.addedAt.localeCompare(b.addedAt) || a.workspaceId.localeCompare(b.workspaceId))
}

/** within ÷ counted to 4 places, half even, as a decimal string (the API's Decimal). */
export function shareText(within: number, counted: number): string {
  const scaled = within * 10000
  let q = Math.floor(scaled / counted)
  const twice = 2 * (scaled - q * counted)
  if (twice > counted || (twice === counted && q % 2 === 1)) q += 1
  return `${Math.floor(q / 10000)}.${String(q % 10000).padStart(4, '0')}`
}

function median(values: number[]): number | null {
  const s = [...values].sort((a, b) => a - b)
  if (!s.length) return null
  const mid = Math.floor(s.length / 2)
  if (s.length % 2) return s[mid]!
  const sum = s[mid - 1]! + s[mid]!
  // Half even, as the API rounds the mean of the two middle values.
  return sum % 2 === 0 ? sum / 2 : Math.floor(sum / 2) % 2 === 0 ? Math.floor(sum / 2) : Math.floor(sum / 2) + 1
}

/** As the API: met or not met only when the partners not known yet cannot change it. */
export function gateVerdict(within: number, counted: number, unknown: number): GateVerdict {
  const total = counted + unknown
  if (!total) return 'cant_tell'
  if (within * 100 >= 60 * total) return 'met'
  if ((within + unknown) * 100 < 60 * total) return 'not_met'
  return 'cant_tell'
}

/** The gate across partners, as the API works it out (``activation.connect_gate``). */
export function demoGate(list: PartnerRow[]): PartnerGate {
  const n = (s: ConnectStatus) => list.filter((r) => r.connect.status === s).length
  const [within, later, notConnected, otherCloud] = [n('within'), n('later'), n('not_connected'), n('other_cloud')]
  const counted = within + later + notConnected + otherCloud
  const [tooSoon, couldntCheck] = [n('too_soon'), n('couldnt_check')]
  return {
    within,
    later,
    notConnected,
    otherCloud,
    tooSoon,
    couldntCheck,
    counted,
    share: counted ? shareText(within, counted) : null,
    threshold: '0.60',
    // Not known yet: couldn't check and too soon to tell, as the API counts them.
    verdict: gateVerdict(within, counted, couldntCheck + tooSoon),
    medianSeconds: median(list.flatMap((r) => (r.connect.seconds === null ? [] : [r.connect.seconds]))),
    windowSeconds: WINDOW_SECONDS,
    partnerTarget: 8,
  }
}

const STEP_KEYS: PartnerStepKey[] = ['workspaceCreated', 'connectStarted', 'connected', 'firstCosts', 'firstRecommendation']
const ACTION_KEYS: PartnerActionKey[] = [
  'recommendationsActedOn',
  'recommendationsDismissed',
  'budgetsCreated',
  'alertSettingsChanged',
  'exportsMade',
  'reportsSent',
]

export function demoPartners(state: DemoPartnerState): PartnerList {
  const list = rows(state)
  const count = <K extends string>(keys: K[], f: (r: PartnerRow, k: K) => number) =>
    Object.fromEntries(keys.map((k) => [k, list.reduce((sum, r) => sum + f(r, k), 0)])) as Record<K, number>
  return {
    asOf: new Date().toISOString(),
    gate: demoGate(list),
    totals: {
      partners: list.length,
      steps: count(STEP_KEYS, (r, k) => (r.steps[k] ? 1 : 0)),
      actions: count(ACTION_KEYS, (r, k) => r.actions[k].count),
      allSixAnswered: list.filter((r) => r.answered === Object.keys(DEMO_QUESTIONS).length).length,
    },
    partners: list,
  }
}

function partnerRow(id: string, state: DemoPartnerState): PartnerRow {
  const row = rows(state).find((r) => r.workspaceId === id)
  if (!row) throw new ApiError(404, 'Not a design partner')
  return row
}

function answer(question: number, a: DemoAnswer | undefined): PartnerAnswer {
  return {
    question,
    wording: DEMO_QUESTIONS[question]!,
    answer: a?.answer ?? null,
    recordedByEmail: a?.recordedByEmail ?? null,
    recordedAt: a?.recordedAt ?? null,
  }
}

export function demoPartner(id: string, state: DemoPartnerState): PartnerDetail {
  const row = partnerRow(id, state)
  const given = answersOf(id, state)
  return { ...row, answers: Object.keys(DEMO_QUESTIONS).map((q) => answer(Number(q), given[Number(q)])) }
}

export function demoAddPartner(id: string, state: DemoPartnerState, workspaces: DemoWorkspace[]): PartnerRow {
  const sample = SAMPLES.find((s) => s.workspaceId === id)
  const known = sample ? { id, name: sample.workspaceName } : workspaces.find((w) => w.id === id)
  if (!known) throw new ApiError(404, 'Workspace not found')
  if (rows(state).some((r) => r.workspaceId === id)) throw new ApiError(409, 'Already a design partner')
  if (sample) state.removed = state.removed.filter((x) => x !== id)
  else state.added[id] = { name: known.name, addedAt: new Date().toISOString() }
  return partnerRow(id, state)
}

/** As the API: the answers go with the partner (a sample's too, if it is added again). */
export function demoRemovePartner(id: string, state: DemoPartnerState): void {
  partnerRow(id, state)
  if (id in state.added) delete state.added[id]
  else state.removed.push(id)
  state.answers[id] = Object.fromEntries(Object.keys(SAMPLE_ANSWERS[id] ?? {}).map((q) => [q, null]))
}

/** As the API: control characters dropped (tab and new line kept), trimmed, 1 to 2,000 long. */
export function demoSaveAnswer(id: string, question: number, text: string, state: DemoPartnerState): PartnerAnswer {
  partnerRow(id, state)
  if (!(question in DEMO_QUESTIONS)) throw new ApiError(422, 'Question must be 1 to 6')
  // eslint-disable-next-line no-control-regex
  const clean = text.replace(/\r\n?/g, '\n').replace(/[\x00-\x08\x0b-\x1f\x7f]/g, '').trim()
  if (text.length > ANSWER_MAX_CHARS) throw new ApiError(422, `At most ${ANSWER_MAX_CHARS} characters`)
  if (!clean) throw new ApiError(422, 'Write the answer, or clear it.')
  const saved = { answer: clean, recordedByEmail: STAFF_EMAIL, recordedAt: new Date().toISOString() }
  ;(state.answers[id] ??= {})[question] = saved
  return answer(question, saved)
}

export function demoClearAnswer(id: string, question: number, state: DemoPartnerState): void {
  partnerRow(id, state)
  if (!(question in DEMO_QUESTIONS)) throw new ApiError(422, 'Question must be 1 to 6')
  ;(state.answers[id] ??= {})[question] = null
}
