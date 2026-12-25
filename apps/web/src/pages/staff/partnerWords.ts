// Plain words for the staff design-partner pages (PRD v2 stage 3c; ADR-034). They load with those
// lazy pages only.

import type { CouldntCheckReason, PartnerActionKey, PartnerConnect, PartnerStepKey } from '../../api/partners'

const num = (n: number) => n.toLocaleString('en')

/** "0.5000" -> "50%", "0.6667" -> "66.67%": read from the API's decimal string, never rounded again. */
export function percent(share: string): string {
  const [whole = '0', frac = ''] = share.split('.')
  const digits = frac.padEnd(4, '0')
  const rest = digits.slice(2).replace(/0+$/, '')
  return `${Number(whole) * 100 + Number(digits.slice(0, 2))}${rest ? `.${rest}` : ''}%`
}

/** 540 -> "9 min", 905 -> "15 min 5 s". */
export function duration(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return m ? `${num(m)} min${s ? ` ${s} s` : ''}` : `${s} s`
}

export const when = (iso: string) =>
  `${new Date(iso).toLocaleString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'UTC' })} UTC`

const REASON: Record<CouldntCheckReason, string> = {
  no_start_record: 'no record of when the workspace was made',
  no_connect_record: 'a cloud connected, but there is no record of when AWS did',
  end_before_start: 'the records are out of order',
}

export function verdict(c: PartnerConnect): string {
  switch (c.status) {
    case 'within':
      return `Within 15 minutes (${duration(c.seconds ?? 0)})`
    case 'later':
      return `Later (${duration(c.seconds ?? 0)})`
    case 'not_connected':
      return 'Not connected'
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

export const PARTNERS = {
  title: 'Design partners',
  intro: 'Every figure comes from records the app already keeps, and names the rows behind it.',
  gateTitle: 'Connected AWS within 15 minutes',
  gateShare: (share: string, within: number, counted: number) => `${percent(share)}: ${num(within)} of ${num(counted)} partners`,
  gateNone: "Can't say yet: no partner can be counted.",
  gateTarget: (threshold: string, met: boolean | null) =>
    `Target ${percent(threshold)}: ${met === null ? 'not known yet' : met ? 'met' : 'not met'}`,
  within: 'Within 15 minutes',
  later: 'Later',
  notConnected: 'Not connected',
  tooSoon: 'Too soon to tell (left out)',
  couldntCheck: "Couldn't check (left out)",
  median: 'Median time',
  measured: 'From the workspace being made to the first AWS access check that passed.',
  active: 'Active partners are not measured: the app keeps no sign-in times. Each partner shows its last recorded action instead.',
  allSix: (n: number, of: number) => `All six questions answered: ${num(n)} of ${num(of)}`,
  none: 'No design partners yet.',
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
  funnelRow: (id: number) => `funnel row ${id}`,
  auditRows: (ids: number[]) => (ids.length ? `audit rows ${ids.join(', ')}` : ''),
  start: (at: string, id: number) => `Start: ${when(at)}, funnel row ${id}`,
  end: (at: string, id: string) => `End: ${when(at)}, access check ${id}`,
  actionsTitle: 'Actions',
  lastAction: (at: string, id: number) => `Last recorded action: ${when(at)}, audit row ${id}. Not a visit: reads are not recorded.`,
  questionsTitle: 'The six questions',
  questionsNote: "Write what the partner said. Leave out other people's personal details.",
  save: 'Save',
  clear: 'Clear',
  saved: 'Saved.',
  recorded: (email: string | null, at: string) => `Recorded by ${email ?? 'someone no longer known'}, ${when(at)}`,
  remove: 'Remove from the programme',
  removeConfirm: 'Remove and delete the answers',
  cancel: 'Cancel',
  removeNote: 'The answers are deleted. The audit log keeps that they were recorded, not what they said.',
}
