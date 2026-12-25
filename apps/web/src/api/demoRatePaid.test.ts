// The demo plays the API's rate-paid check (apps/api fx/routes.set_rate_paid): the same 409, code
// and title, against the API's own answers captured by apps/api/tests/test_fxt.py
// (test_fxt_ac2_r2_...) in src/api/__fixtures__/fx.ratepaid.conflict.json.
import { beforeEach, describe, expect, it } from 'vitest'

import conflicts from './__fixtures__/fx.ratepaid.conflict.json'
import { DemoApi, rateFarTitle } from './demo'
import { ApiError, RATE_FAR } from './types'

async function refusal(run: () => Promise<unknown>): Promise<ApiError> {
  try {
    await run()
  } catch (e) {
    if (e instanceof ApiError) return e
    throw e
  }
  throw new Error('expected a refusal')
}

describe('demo rate paid (PRD v2 FXT AC2, review r3)', () => {
  beforeEach(() => localStorage.clear())

  it("FXT-AC2 r3 the demo's 409 title is the API's, word for word (capture)", () => {
    for (const c of [conflicts.far, conflicts.unchecked]) {
      expect(c.problem).toMatchObject({ status: 409, code: RATE_FAR })
      expect(rateFarTitle(c.currency, c.rate, c.month, c.average)).toBe(c.problem.title)
    }
  })

  it('FXT-AC2 r3 the demo asks to confirm a far rate, and a rate for a month without an official average', async () => {
    const api = new DemoApi(0)
    api.openSample() // paid in NGN, the demo's official average 1,530.25 every month
    const tenantId = (await api.me()).memberships[0]!.tenantId
    const far = await refusal(() => api.setRatePaid(tenantId, '2023-08', '15000'))
    expect([far.status, far.code, far.message]).toEqual([409, RATE_FAR, rateFarTitle('NGN', '15000', '2023-08', '1530.250000')])
    // A currency the demo has no official rate for: nothing to check against, so it asks too.
    await api.updateTenant(tenantId, { paidInCurrency: 'XOF' })
    expect((await api.officialRate(tenantId, '2023-09')).rate).toBeNull()
    const unchecked = await refusal(() => api.setRatePaid(tenantId, '2023-09', '15000'))
    expect([unchecked.status, unchecked.code, unchecked.message]).toEqual([409, RATE_FAR, rateFarTitle('XOF', '15000', '2023-09', null)])
    expect((await api.ratesPaid(tenantId)).months).toEqual([])
    // Confirmed, it is saved.
    await api.setRatePaid(tenantId, '2023-09', '15000', true)
    expect((await api.ratesPaid(tenantId)).months.map((m) => [m.month, m.rate])).toEqual([['2023-09', '15000.000000']])
  })
})
