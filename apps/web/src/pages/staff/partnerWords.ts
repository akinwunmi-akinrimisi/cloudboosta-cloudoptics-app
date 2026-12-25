// Plain words for the staff design-partner pages (PRD v2 stage 3c; ADR-034). They load with those
// lazy pages only.

import type { CouldntCheckReason, GateVerdict, PartnerActionKey, PartnerConnect, PartnerStepKey } from '../../api/partners'
import { num } from './words'

const PERCENT = new Intl.NumberFormat('en', { style: 'percent', maximumFractionDigits: 2 })

/** "0.5000" -> "50%", "0.6667" -> "66.67%": the API's 4-place share, as a percentage. */
export const percent = (share: string) => PERCENT.format(Number(share))

/** 540 -> "9 min", 905 -> "15 min 5 s". */
export function duration(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return m ? `${num(m)} min${s ? ` ${s} s` : ''}` : `${s} s`
}

export const when = (iso: string) =>
  `${new Date(iso).toLocaleString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC' })} UTC`

const ROW = { funnel: 'funnel row', audit: 'audit row', user: 'sign-up of user', run: 'access check' } as const

/** The rows behind a figure, the one way they are written: "audit rows 2201, 2207". */
export function source(kind: keyof typeof ROW, ids: readonly (number | string)[]): string {
  if (!ids.length) return ''
  const name = ids.length > 1 && kind !== 'user' && kind !== 'run' ? `${ROW[kind]}s` : ROW[kind]
  return `${name} ${ids.join(', ')}`
}

const REASON: Record<CouldntCheckReason, string> = {
  no_start_record: 'nobody outside Cloudoptics staff has signed up to it yet',
  no_connect_record: 'AWS is connected, but there is no record of when',
  connected_earlier: 'a cloud connected earlier, and the record of which one is gone',
  end_before_start: 'AWS was connected before the customer signed up',
}

export function verdict(c: PartnerConnect): string {
  switch (c.status) {
    case 'within':
      return `Within 15 minutes (${duration(c.seconds ?? 0)})`
    case 'later':
      return `Later (${duration(c.seconds ?? 0)})`
    case 'not_connected':
      return 'Not connected'
    case 'other_cloud':
      return 'Connected another cloud, not AWS'
    case 'too_soon':
      return 'Too soon to tell'
    default:
      return `Couldn't check: ${c.reason ? REASON[c.reason] : 'no record'}`
  }
}

export const STEP_LABEL: Record<PartnerStepKey, string> = {
  workspaceCreated: 'Workspace created',
  connectStarted: 'Started connecting',
  connected: 'A cloud connected',
  firstCosts: 'First costs',
  firstRecommendation: 'First recommendation',
}

export const ACTION_LABEL: Record<PartnerActionKey, string> = {
  recommendationsActedOn: 'Recommendations acted on',
  recommendationsDismissed: 'Recommendations dismissed',
  budgetsCreated: 'Budgets created',
  alertSettingsChanged: 'Alert settings changed',
  exportsMade: 'Exports made',
  reportsSent: 'Reports sent',
}

/** The partners not known yet: both kinds can still decide the verdict (ADR-034). */
const unknown = (couldntCheck: number, tooSoon: number) => `${num(couldntCheck)} couldn't be checked, ${num(tooSoon)} too soon to tell`

const VERDICT: Record<GateVerdict, string> = {
  met: 'met',
  not_met: 'not met',
  cant_tell: "can't tell yet: the partners we couldn't check, or that are too soon to tell, could decide it",
}

export const PARTNERS = {
  title: 'Design partners',
  intro: 'Every figure comes from records the app already keeps, and names the rows behind it.',
  gateTitle: 'Connected AWS within 15 minutes',
  gateShare: (share: string, within: number, counted: number, couldntCheck: number, tooSoon: number) =>
    `${percent(share)}: ${num(within)} of ${num(counted)} partners we could check connected AWS within 15 minutes; not known yet: ${unknown(couldntCheck, tooSoon)}`,
  gateNone: (couldntCheck: number, tooSoon: number) => `No partner can be counted yet: ${unknown(couldntCheck, tooSoon)}.`,
  gateVerdict: (threshold: string, v: GateVerdict) => `Target ${percent(threshold)}: ${VERDICT[v]}`,
  gatePartners: (partners: number, target: number) =>
    `Partners in the programme: ${num(partners)}, against a target of ${num(target)} active partners (a separate part of the exit gate).`,
  within: 'Within 15 minutes',
  later: 'Later',
  notConnected: 'Not connected',
  otherCloud: 'Another cloud, not AWS (counted as not within)',
  tooSoon: 'Too soon to tell (not in the share; could decide the verdict)',
  couldntCheck: "Couldn't check",
  median: 'Median time',
  measured: 'From when the first person outside Cloudoptics staff signed up, to the first AWS access check that passed.',
  active: 'Active partners are not measured yet: what counts as active is still to be decided. Each partner shows its last recorded action instead.',
  allSix: (n: number, of: number) => `All six questions answered: ${num(n)} of ${num(of)}`,
  none: 'No design partners yet.',
  tableRegion: 'Design partners table (scrolls sideways)',
  colWorkspace: 'Workspace',
  colConnect: 'Connected AWS',
  colActions: 'Actions',
  colLast: 'Last recorded action',
  colAnswers: 'Answers',
  answered: (n: number) => `${num(n)} of 6`,
  nothing: 'None',
  addTitle: 'Add a design partner',
  workspaceId: 'Workspace ID',
  add: 'Add',
  added: (name: string) => `${name} added.`,
  back: 'Back to design partners',
  stepsTitle: 'Activation',
  noRecord: 'No record',
  start: (at: string, userId: string) => `Start: ${when(at)}, ${source('user', [userId])}`,
  end: (at: string, runId: string) => `End: ${when(at)}, ${source('run', [runId])}`,
  actionsTitle: 'Actions',
  lastAction: (at: string, id: number) => `Last recorded action: ${when(at)}, ${source('audit', [id])}. Not a visit: reads are not recorded.`,
  questionsTitle: 'The six questions',
  questionsNote: "Write what the partner said. Leave out other people's personal details.",
  chars: (n: number, max: number) =>
    n > max ? `${num(n)} of ${num(max)} characters: ${num(n - max)} too many` : `${num(n)} of ${num(max)} characters`,
  save: 'Save',
  clear: 'Clear',
  clearNote: 'Clear this answer? It is deleted; the audit log keeps only that it was cleared.',
  clearConfirm: 'Clear the answer',
  saved: 'Saved.',
  recorded: (email: string | null, at: string) => `Recorded by ${email ?? 'former staff'}, ${when(at)}`,
  remove: 'Remove from the programme',
  removeConfirm: 'Remove and delete the answers',
  cancel: 'Cancel',
  removeNote: 'The answers are deleted. The audit log keeps that they were recorded, not what they said.',
}
