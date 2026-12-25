// The design-partner programme (PRD v2 stage 3c; ADR-034): Cloudoptics staff only, with MFA.
// The types are the API's (apps/api/src/cloudoptics/analytics/partners.py) field for field; the
// API's own tests write the captures that partners.test.ts checks them against.

/** "Connected AWS within 15 minutes" for one partner (analytics/activation.py). */
export type ConnectStatus = 'within' | 'later' | 'not_connected' | 'other_cloud' | 'too_soon' | 'couldnt_check'
export type CouldntCheckReason = 'no_start_record' | 'no_connect_record' | 'connected_earlier' | 'end_before_start'
/** Met or not met only when the partners that couldn't be checked cannot change it. */
export type GateVerdict = 'met' | 'not_met' | 'cant_tell'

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
  /** When the workspace's first member who is not Cloudoptics staff signed up. */
  startedAt: string | null
  /** That member's user id. */
  startUserId: string | null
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
  /** Read from the staff member's account; null once it is gone (former staff). */
  addedByEmail: string | null
  steps: PartnerSteps
  connect: PartnerConnect
  actions: PartnerActions
  /** The newest audit row a person in the workspace wrote (never staff): not a visit. */
  lastAction: { auditId: number; at: string } | null
  answered: number
}

export interface PartnerAnswer {
  question: number
  wording: string
  answer: string | null
  /** With an answer, null is former staff (the account is gone). */
  recordedByEmail: string | null
  recordedAt: string | null
}

export interface PartnerDetail extends PartnerRow {
  answers: PartnerAnswer[]
}

/** The exit gate's "60% connected within 15 minutes", and its other number (at least 8 active
 * partners), never folded into the verdict. Decimals are strings, as the API sends. */
export interface PartnerGate {
  within: number
  later: number
  notConnected: number
  otherCloud: number
  tooSoon: number
  couldntCheck: number
  /** The share's denominator: within, later, not connected and another cloud. */
  counted: number
  share: string | null
  threshold: string
  verdict: GateVerdict
  medianSeconds: number | null
  windowSeconds: number
  partnerTarget: number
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
