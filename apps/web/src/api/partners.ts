// The design-partner programme (PRD v2 stage 3c; ADR-034): Cloudoptics staff only, with MFA.
// The types are the API's (apps/api/src/cloudoptics/analytics/partners.py) field for field; the
// API's own tests write the captures that partners.test.ts checks them against.

/** "Connected AWS within 15 minutes" for one partner (analytics/activation.py). */
export type ConnectStatus = 'within' | 'later' | 'not_connected' | 'too_soon' | 'couldnt_check'
export type CouldntCheckReason = 'no_start_record' | 'no_connect_record' | 'end_before_start'

/** A first-time funnel step and its row. */
export interface PartnerStep {
  eventId: number
  at: string
}

export interface PartnerSteps {
  workspaceCreated: PartnerStep | null
  connectStarted: PartnerStep | null
  /** The funnel's: any cloud's first validation that worked. */
  connected: PartnerStep | null
  firstCosts: PartnerStep | null
  firstRecommendation: PartnerStep | null
}

export interface PartnerConnect {
  status: ConnectStatus
  reason: CouldntCheckReason | null
  seconds: number | null
  startedAt: string | null
  /** The workspace_created funnel row. */
  startEventId: number | null
  connectedAt: string | null
  /** The first succeeded AWS connection.validate run. */
  endRunId: string | null
}

/** A count and the audit rows behind it. */
export interface PartnerMeasure {
  count: number
  auditIds: number[]
}

export interface PartnerActions {
  recommendationsActedOn: PartnerMeasure
  recommendationsDismissed: PartnerMeasure
  budgetsCreated: PartnerMeasure
  alertSettingsChanged: PartnerMeasure
  exportsMade: PartnerMeasure
  reportsSent: PartnerMeasure
}

export type PartnerActionKey = keyof PartnerActions
export type PartnerStepKey = keyof PartnerSteps

export interface PartnerRow {
  workspaceId: string
  workspaceName: string
  addedAt: string
  addedByEmail: string | null
  steps: PartnerSteps
  connect: PartnerConnect
  actions: PartnerActions
  /** The newest audit row a person in the workspace wrote: not a visit. */
  lastAction: { auditId: number; at: string } | null
  answered: number
}

export interface PartnerAnswer {
  question: number
  wording: string
  answer: string | null
  recordedByEmail: string | null
  recordedAt: string | null
}

export interface PartnerDetail extends PartnerRow {
  answers: PartnerAnswer[]
}

/** The exit gate's "60% connected within 15 minutes". Decimals are strings, as the API sends. */
export interface PartnerGate {
  within: number
  later: number
  notConnected: number
  tooSoon: number
  couldntCheck: number
  share: string | null
  threshold: string
  met: boolean | null
  medianSeconds: number | null
  windowSeconds: number
}

export interface PartnerList {
  asOf: string
  gate: PartnerGate
  totals: {
    partners: number
    steps: Record<PartnerStepKey, number>
    actions: Record<PartnerActionKey, number>
    allSixAnswered: number
  }
  partners: PartnerRow[]
}

/** The longest answer the API takes (partner_questions.ANSWER_MAX_CHARS). */
export const ANSWER_MAX_CHARS = 2000

export interface PartnerApi {
  // Staff only (platform admins with MFA); every read is in the workspace's audit log.
  listPartners(): Promise<PartnerList>
  /** 404 for an unknown workspace, 409 when it is already a partner. */
  addPartner(workspaceId: string): Promise<PartnerRow>
  getPartner(workspaceId: string): Promise<PartnerDetail>
  /** Takes the workspace out of the programme; its answers are deleted. */
  removePartner(workspaceId: string): Promise<void>
  saveAnswer(workspaceId: string, question: number, answer: string): Promise<PartnerAnswer>
  clearAnswer(workspaceId: string, question: number): Promise<void>
}

export const partnerPath = {
  list: () => '/v1/admin/partners',
  one: (w: string) => `/v1/admin/partners/${encodeURIComponent(w)}`,
  answer: (w: string, q: number) => `/v1/admin/partners/${encodeURIComponent(w)}/answers/${q}`,
}
