// The design-partner captures (stage 3c, ADR-034), written by the API's own tests
// (apps/api/tests/test_design_partners.py::test_partner_captures_written):
//   - src/api/__fixtures__/partners.list.json (GET /v1/admin/partners)
//   - src/api/__fixtures__/partners.detail.json (GET /v1/admin/partners/{workspace_id})
// Each parses as the type the staff pages declare, field for field, and the demo answers with the
// same shapes.
import { describe, expect, it } from 'vitest'

import detail from './__fixtures__/partners.detail.json'
import list from './__fixtures__/partners.list.json'
import { mismatch, type Shape } from './captureShape'
import {
  DEMO_QUESTIONS,
  demoAddPartner,
  demoClearAnswer,
  demoGate,
  demoPartner,
  demoPartners,
  demoRemovePartner,
  demoSaveAnswer,
  emptyPartnerState,
  gateVerdict,
  shareText,
} from './demoPartners'
import { partnerPath, type ConnectStatus, type PartnerRow } from './partners'

const STEP: Shape = { either: ['null', { eventId: 'number', at: 'string' }] }
const MEASURE: Shape = { count: 'number', auditIds: ['number'] }
const ROW: Shape = {
  workspaceId: 'string',
  workspaceName: 'string',
  addedAt: 'string',
  addedByEmail: 'string|null',
  steps: { workspaceCreated: STEP, connectStarted: STEP, connected: STEP, firstCosts: STEP, firstRecommendation: STEP },
  connect: {
    status: { oneOf: ['within', 'later', 'not_connected', 'other_cloud', 'too_soon', 'couldnt_check'] },
    reason: { oneOf: [null, 'no_start_record', 'no_connect_record', 'connected_earlier', 'end_before_start'] },
    seconds: 'number|null',
    startedAt: 'string|null',
    startUserId: 'string|null',
    connectedAt: 'string|null',
    endRunId: 'string|null',
  },
  actions: {
    recommendationsActedOn: MEASURE,
    recommendationsDismissed: MEASURE,
    budgetsCreated: MEASURE,
    alertSettingsChanged: MEASURE,
    exportsMade: MEASURE,
    reportsSent: MEASURE,
  },
  lastAction: { either: ['null', { auditId: 'number', at: 'string' }] },
  answered: 'number',
}
const COUNTS = (keys: string[]): Shape => Object.fromEntries(keys.map((k) => [k, 'number']))
export const PARTNER_LIST: Shape = {
  asOf: 'string',
  gate: {
    within: 'number',
    later: 'number',
    notConnected: 'number',
    otherCloud: 'number',
    tooSoon: 'number',
    couldntCheck: 'number',
    counted: 'number',
    share: 'string|null',
    threshold: 'string',
    verdict: { oneOf: ['met', 'not_met', 'cant_tell'] },
    medianSeconds: 'number|null',
    windowSeconds: 'number',
    partnerTarget: 'number',
  },
  totals: {
    partners: 'number',
    steps: COUNTS(['workspaceCreated', 'connectStarted', 'connected', 'firstCosts', 'firstRecommendation']),
    actions: COUNTS(['recommendationsActedOn', 'recommendationsDismissed', 'budgetsCreated', 'alertSettingsChanged', 'exportsMade', 'reportsSent']),
    allSixAnswered: 'number',
  },
  partners: [ROW],
}
const ANSWER: Shape = { question: 'number', wording: 'string', answer: 'string|null', recordedByEmail: 'string|null', recordedAt: 'string|null' }
export const PARTNER_DETAIL: Shape = { ...(ROW as Record<string, Shape>), answers: [ANSWER] }

describe('3c design-partner captures', () => {
  it("3c-gate: the API's list and one partner parse as the declared types", () => {
    expect(mismatch(list, PARTNER_LIST)).toBeNull()
    expect(mismatch(detail, PARTNER_DETAIL)).toBeNull()
    // The share is a decimal string, never a number.
    expect(mismatch({ ...list, gate: { ...list.gate, share: 1 } }, PARTNER_LIST)).toMatch(/gate\.share/)
  })

  it("3c-gate: the demo answers with the API's shapes; another cloud counts as not within", () => {
    const state = emptyPartnerState()
    const demo = demoPartners(state)
    expect(mismatch(demo, PARTNER_LIST)).toBeNull()
    expect(mismatch(demoPartner(demo.partners[0]!.workspaceId, state), PARTNER_DETAIL)).toBeNull()
    expect(demo.gate).toMatchObject({
      within: 1,
      later: 1,
      notConnected: 1,
      otherCloud: 1,
      couldntCheck: 1,
      counted: 4,
      share: '0.2500',
      verdict: 'not_met',
      medianSeconds: 1470,
      partnerTarget: 8,
    })
  })

  it("3c-gate: the demo's verdict is the API's: couldn't-check partners can stop a met", () => {
    expect(gateVerdict(2, 2, 8)).toBe('cant_tell')
    expect(gateVerdict(6, 10, 0)).toBe('met')
    expect(gateVerdict(6, 9, 1)).toBe('met')
    expect(gateVerdict(5, 9, 1)).toBe('cant_tell')
    expect(gateVerdict(4, 9, 1)).toBe('not_met')
    expect(gateVerdict(0, 0, 0)).toBe('cant_tell')
  })

  it("3c-gate: the demo's gate passes the partners not known yet (couldn't check, too soon) to its verdict", () => {
    const base = demoPartners(emptyPartnerState()).partners[0]!
    const row = (status: ConnectStatus): PartnerRow => ({ ...base, connect: { ...base.connect, status, seconds: status === 'within' ? 540 : null } })
    expect(demoGate([row('within')]).verdict).toBe('met')
    expect(demoGate([row('within'), row('couldnt_check')])).toMatchObject({ counted: 1, couldntCheck: 1, verdict: 'cant_tell' })
    expect(demoGate([row('within'), row('too_soon')])).toMatchObject({ counted: 1, tooSoon: 1, verdict: 'cant_tell' })
    expect(demoGate([row('within'), row('later'), row('too_soon')])).toMatchObject({ counted: 2, verdict: 'cant_tell' })
    expect(demoGate([row('later'), row('later'), row('too_soon')]).verdict).toBe('not_met')
  })

  it("3c-2: the demo's six questions are the API's, word for word and by number", () => {
    expect(detail.answers.map((a) => [a.question, a.wording])).toEqual(Object.entries(DEMO_QUESTIONS).map(([q, w]) => [Number(q), w]))
  })

  it('3c-2: the demo records, edits and clears answers as the API does', () => {
    const state = emptyPartnerState()
    const id = demoPartners(state).partners[2]!.workspaceId
    expect(demoSaveAnswer(id, 3, '  Line one\r\nline two\u0007 ', state).answer).toBe('Line one\nline two')
    expect(() => demoSaveAnswer(id, 7, 'x', state)).toThrow()
    expect(() => demoSaveAnswer(id, 3, '   ', state)).toThrow()
    expect(() => demoSaveAnswer(id, 3, 'x'.repeat(2001), state)).toThrow()
    expect(demoPartner(id, state).answered).toBe(1)
    demoClearAnswer(id, 3, state)
    expect(demoPartner(id, state).answers[2]!.answer).toBeNull()
    // Removing a partner deletes its answers, a sample's too.
    const kola = demoPartners(state).partners[0]!.workspaceId
    demoRemovePartner(kola, state)
    expect(() => demoPartner(kola, state)).toThrow()
    demoAddPartner(kola, state, [])
    expect(demoPartner(kola, state).answered).toBe(0)
    expect(() => demoAddPartner(kola, state, [])).toThrow(/Already/)
    expect(() => demoAddPartner('not-a-workspace', state, [])).toThrow(/not found/)
  })

  it('the share is rounded half even to 4 places, as the API does', () => {
    expect(shareText(1, 3)).toBe('0.3333')
    expect(shareText(2, 3)).toBe('0.6667')
    expect(shareText(1, 1)).toBe('1.0000')
    expect(shareText(1, 20000)).toBe('0.0000') // 0.00005: a half, to the even 0.0000
    expect(shareText(3, 20000)).toBe('0.0002') // 0.00015: a half, to the even 0.0002
    expect(shareText(5, 80000)).toBe('0.0001') // 0.0000625 rounds up
  })

  it('the paths are the routes the API serves', () => {
    expect(partnerPath.list()).toBe('/v1/admin/partners')
    expect(partnerPath.one('w 1')).toBe('/v1/admin/partners/w%201')
    expect(partnerPath.answer('w', 6)).toBe('/v1/admin/partners/w/answers/6')
  })
})
