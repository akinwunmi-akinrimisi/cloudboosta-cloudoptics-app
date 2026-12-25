// PRD v2 CRD's captures, written by the API's own tests (apps/api/tests/test_crd.py): the credits
// runway in a GBP reader's currency with two credits (credits.json), its cliff with the "cut before
// the cliff" list (credits.cliff.json) and a cliff further out than 90 days, with no list
// (credits.cliff.far.json). Each parses as the type the Costs page declares, field for field, and
// so do the demo's answers.
import { afterEach, describe, expect, it, vi } from 'vitest'

import runway from './__fixtures__/credits.json'
import cliff from './__fixtures__/credits.cliff.json'
import far from './__fixtures__/credits.cliff.far.json'
import { mismatch, type Shape } from './captureShape'
import { SHOWN_OR_NULL } from './deployShapes'
import { DemoApi } from './demo'
import { HttpApi } from './http'

const STATUS: Shape = { oneOf: ['no_credits', 'no_balance', 'ok', 'ending_soon', 'used_up', 'balance_outdated'] }
const PART: Shape = { amountUsd: 'number', expiresOn: 'string|null' }
const SHOWN: Shape = (SHOWN_OR_NULL as { either: Shape[] }).either[1]!

const CREDITS: Shape = {
  status: STATUS,
  dataThrough: 'string|null',
  appliedMonthUsd: 'number',
  burnUsdDay: 'number',
  burnDays: 'number',
  spendBeforeCreditsUsdMonth: 'number',
  balance: {
    either: [
      'null',
      { amountUsd: 'number', asOf: 'string', expiresOn: 'string|null', note: 'string|null', enteredBy: 'string|null', enteredAt: 'string', credits: [PART] },
    ],
  },
  usedSinceBalanceUsd: 'number|null',
  remainingUsd: 'number|null',
  daysLeft: 'number|null',
  depletionDate: 'string|null',
  expiresFirst: 'boolean',
  daily: [{ date: 'string', amount: 'number' }],
  expiringUnusedUsd: 'number',
  appliedMonthShown: SHOWN_OR_NULL,
  usedSinceBalanceShown: SHOWN_OR_NULL,
  remainingShown: SHOWN_OR_NULL,
  burnShown: SHOWN_OR_NULL,
  expiringUnusedShown: SHOWN_OR_NULL,
}

const CLIFF: Shape = {
  status: STATUS,
  depletionDate: 'string|null',
  daysLeft: 'number|null',
  expiresFirst: 'boolean',
  month: 'string|null',
  method: { oneOf: ['trend', 'run_rate', null] },
  billUsd: 'number|null',
  billShown: SHOWN_OR_NULL,
  billLowShown: SHOWN_OR_NULL,
  billHighShown: SHOWN_OR_NULL,
  cuts: { either: ['null', [{ id: 'string', title: 'string', savingUsdMonth: 'number', savingShown: SHOWN, riskLevel: 'string', effort: 'string' }]] },
  cutsTotalShown: SHOWN_OR_NULL,
  billAfterCutsShown: SHOWN_OR_NULL,
}

async function demoWithBills(): Promise<{ api: DemoApi; tenantId: string }> {
  const api = new DemoApi(0)
  await api.signIn('ada@example.com')
  const tenant = await api.createTenant({ name: 'Lagos Labs', countryCode: 'NG' })
  const setup = await api.createConnection(tenant.id, { awsAccountId: '210987654326', accountType: 'standalone', createCurExport: true })
  await api.validateConnection(tenant.id, setup.connection.id)
  return { api, tenantId: tenant.id }
}

afterEach(() => vi.unstubAllGlobals())

describe("PRD v2 CRD's captures", () => {
  it('parse as the declared types: the runway, the cliff with its list and the cliff further out', () => {
    expect(mismatch(runway, CREDITS)).toBeNull()
    expect(mismatch(cliff, CLIFF)).toBeNull()
    expect(mismatch(far, CLIFF)).toBeNull()
    // What the screens read: amounts as decimal strings in the reader's currency, a list or null.
    expect(runway.remainingShown).toMatchObject({ amount: '1160.00', currency: 'GBP', kind: 'latest' })
    expect(runway.balance.credits).toHaveLength(2)
    expect(cliff.cuts.map((x) => x.savingShown.amount)).toEqual(['56.00', '40.00', '32.00', '24.00', '16.00'])
    expect(far.cuts).toBeNull()
  })

  it('the checker catches a drift: an amount sent as a number, a status it does not know, a field gone', () => {
    expect(mismatch({ ...cliff, billShown: { ...cliff.billShown, amount: 496 } }, CLIFF)).toMatch(/billShown/)
    expect(mismatch({ ...runway, status: 'expired' }, CREDITS)).toMatch(/status: "expired" is not one of/)
    const { expiringUnusedUsd: _gone, ...older } = runway
    expect(mismatch(older, CREDITS)).toMatch(/expiringUnusedUsd: missing/)
  })

  it('HttpApi reads the cliff from its own route', async () => {
    const urls: string[] = []
    vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
      urls.push(`${init.method} ${url}`)
      return new Response(JSON.stringify(cliff), { status: 200, headers: { 'content-type': 'application/json' } })
    })
    expect(await new HttpApi('/api').getCreditsCliff('t')).toEqual(cliff)
    expect(urls).toEqual(['GET /api/v1/tenants/t/costs/credits/cliff'])
  })

  it("the demo's answers have the same shapes, with several credits", async () => {
    const { api, tenantId } = await demoWithBills()
    const today = new Date().toISOString().slice(0, 10)
    const next = new Date(Date.now() + 40 * 86_400_000).toISOString().slice(0, 10)
    const r = await api.setCreditBalance(tenantId, {
      asOf: today,
      credits: [
        { amountUsd: 600, expiresOn: null },
        { amountUsd: 2000, expiresOn: next },
      ],
    })
    expect(mismatch(r, CREDITS)).toBeNull()
    // Soonest expiry first; the open-ended credit last.
    expect(r.balance!.credits).toEqual([
      { amountUsd: 2000, expiresOn: next },
      { amountUsd: 600, expiresOn: null },
    ])
    expect(r.expiringUnusedUsd).toBeGreaterThan(0)
    expect(mismatch(await api.getCreditsCliff(tenantId), CLIFF)).toBeNull()
    await expect(api.setCreditBalance(tenantId, { amountUsd: 10, credits: [{ amountUsd: 10 }] })).rejects.toThrow(/either/)
  })
})
