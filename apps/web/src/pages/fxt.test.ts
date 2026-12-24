import { describe, expect, it } from 'vitest'

import { demoShow, type DemoRateOn } from '../api/demoMoney'
import type { RateGap } from '../lib/currency'
import { gapSentence } from './Costs'
import { rateTile } from './Workspace'

/** The rate paid and the market rate standing in for a month without one (PRD v2 FXT). */
describe('exchange-rate truth (PRD v2 FXT)', () => {
  const gap = (over: Partial<RateGap>): RateGap => ({
    month: '2023-04',
    paidRate: '1600.000000',
    officialRate: '1514.444444',
    usd: '36.00',
    gap: '3080.00',
    estimated: false,
    ...over,
  })

  it("FXT-AC4 lays out the server's gap, never working it out", () => {
    expect(gapSentence(gap({}), 'NGN')).toBe(
      'You paid ₦3,080.00 more than the official rate (NGN 1,600.00 per USD against NGN 1,514.444444 on average).',
    )
    // The digits are the server's, half to even already: nothing is rounded again here.
    expect(gapSentence(gap({ gap: '-12.50', paidRate: '1500.000000' }), 'NGN')).toBe(
      'You paid ₦12.50 less than the official rate (NGN 1,500.00 per USD against NGN 1,514.444444 on average).',
    )
    expect(gapSentence(gap({ gap: '0.00' }), 'NGN')).toBe('You paid the official rate.')
    expect(gapSentence(gap({ estimated: true }), 'NGN')).toContain('against about NGN 1,514.444444 on average')
    // No gap: say why, never a gap of zero (fail closed; review r2 item 10).
    expect(gapSentence(gap({ gap: null, officialRate: null }), 'NGN')).toBe(
      'No gap shown: some days with spend have no official rate.',
    )
    expect(gapSentence(gap({ gap: null, officialRate: null, usd: '0.00' }), 'NGN')).toBe(
      'No bill this month, so no gap to show.',
    )
  })

  it('FXT-AC7 a month without a rate paid reads at the market rate, marked estimated', () => {
    const tile = rateTile('NGN', {
      currency: 'NGN',
      basis: 'paid',
      quote: { currency: 'NGN', rate: '1576.157500', rateDate: '2026-12-01', basis: 'market', source: 'manual', estimated: true },
    })
    expect(tile.value).toBe('1 USD = ≈NGN 1,576.1575')
    expect(tile.note).toBe('Market rate set by Cloudoptics staff · 1 Dec (estimated)')
    const paid = rateTile('NGN', {
      currency: 'NGN',
      basis: 'paid',
      quote: { currency: 'NGN', rate: '1600.000000', rateDate: '2026-11-01', basis: 'paid', source: 'paid', estimated: false },
    })
    expect(paid.value).toBe('1 USD = NGN 1,600.00')
    expect(paid.note).toBe('The rate you paid, entered by your admin · 1 Nov')
  })

  it("FXT-AC3 FXT-AC7 the demo converts each day at the reader's basis: the rate paid, else the market rate", () => {
    const on: DemoRateOn = (day) =>
      day.startsWith('2023-10')
        ? { rate: '1600.000000', rateDate: '2023-10-01', basis: 'paid', estimated: false }
        : { rate: '1580.000000', rateDate: day, basis: 'market', estimated: true }
    const [both, october] = demoShow(
      [{ days: [['2023-10-05', '10'], ['2023-11-03', '20']] }, { days: [['2023-10-05', '10.25']] }],
      'NGN',
      on,
      '2023-11-03',
    )
    // 10 x 1,600 + 20 x 1,580 = 47,600, estimated because November's rate stands in.
    expect(both).toMatchObject({ amount: '47600.00', currency: 'NGN', estimated: true, rate: null, basis: null })
    expect(october).toMatchObject({ amount: '16400.00', estimated: false, rate: '1600.000000', basis: 'paid', rateDate: '2023-10-05' })
  })
})
