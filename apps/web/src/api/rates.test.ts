// The rate desk's capture (ADR-010, FR-FX-06/07), written by the API's own test
// (apps/api/tests/test_fx_stale.py::test_fx_stale_staff_rates_show_working_days_and_the_stale_flag):
//   - src/api/__fixtures__/fx.staffrates.json (GET /v1/admin/fx/rates?today=2027-01-11)
// It parses as the type the staff page declares, field for field; the demo answers with the same
// shape and counts working days as the API does (fx/stale.py).
import { describe, expect, it } from 'vitest'

import staffRates from './__fixtures__/fx.staffrates.json'
import { mismatch, type Shape } from './captureShape'
import { demoStaffRates, lagosDay, STALE_AFTER, workingDaysSince } from './demoRates'
import { ratePath, type StaffRates } from './rates'

const RATE: Shape = {
  currency: 'string',
  rate: 'string',
  rateDate: 'string',
  basis: { oneOf: ['official', 'market'] },
  workingDaysSinceUpdate: 'number',
  stale: 'boolean',
}
const RATES: Shape = { today: 'string', staleAfter: 'number', rates: [RATE], futureOnly: 'number' }

describe('FX-STALE the staff rates capture and the demo', () => {
  it('FX-STALE the capture is the declared type, and the demo answers the same shape', () => {
    expect(mismatch(staffRates, RATES)).toBeNull()
    const typed: StaffRates = staffRates as StaffRates
    expect(typed.staleAfter).toBe(STALE_AFTER)
    expect(typed.futureOnly).toBe(1)
    // One row per currency and basis: XSM's fresh official rate does not hide its stale market rate.
    expect(typed.rates.map((c) => [c.currency, c.basis, c.workingDaysSinceUpdate, c.stale])).toEqual([
      ['XSL', 'official', 5, true],
      ['XSM', 'market', 8, true],
      ['XSM', 'official', 0, false],
      ['XSN', 'official', 8, true],
      ['XSO', 'official', 3, false],
    ])
    const demo = demoStaffRates(new Date('2027-01-11T07:15:00Z'), { NGN: 1530.25, GHS: 15.5, KES: 129.4 })
    expect(mismatch(demo, RATES)).toBeNull()
    expect(ratePath.staff()).toBe('/v1/admin/fx/rates')
  })

  it('FX-STALE the demo counts the capture its own way to the same ages', () => {
    for (const c of staffRates.rates) {
      const days = workingDaysSince(c.rateDate, staffRates.today)
      expect([c.currency, days, days > STALE_AFTER]).toEqual([c.currency, c.workingDaysSinceUpdate, c.stale])
    }
  })

  it('FX-STALE working days: Friday to Monday is 1, weekends count from Monday, 3 is fresh and 4 stale', () => {
    expect(workingDaysSince('2027-01-08', '2027-01-11')).toBe(1)
    expect(workingDaysSince('2027-01-08', '2027-01-12')).toBe(2)
    expect(workingDaysSince('2027-01-09', '2027-01-11')).toBe(1)
    expect(workingDaysSince('2027-01-10', '2027-01-14')).toBe(4)
    expect(workingDaysSince('2027-01-04', '2027-01-07')).toBe(3)
    expect(workingDaysSince('2027-01-04', '2027-01-08')).toBe(4)
    expect(workingDaysSince('2027-01-12', '2027-01-11')).toBe(0)
    expect(workingDaysSince('2026-01-01', '2027-01-01')).toBe(261)
  })

  it('FX-STALE Lagos midnight: 23:30 UTC is already the next day', () => {
    expect(lagosDay(new Date('2027-01-07T22:30:00Z'))).toBe('2027-01-07')
    expect(lagosDay(new Date('2027-01-07T23:30:00Z'))).toBe('2027-01-08')
  })

  it('FX-STALE the demo shows one stale currency and one at the limit', () => {
    for (const now of ['2027-01-11T07:15:00Z', '2027-01-09T12:00:00Z', '2027-01-07T23:30:00Z']) {
      const demo = demoStaffRates(new Date(now), { NGN: 1530.25, GHS: 15.5, KES: 129.4 })
      expect(demo.rates.map((c) => [c.currency, c.workingDaysSinceUpdate, c.stale])).toEqual([
        ['GHS', 6, true],
        ['KES', 3, false],
        ['NGN', 0, false],
      ])
      expect(demo.rates[2]!.rate).toBe('1530.250000')
    }
  })
})
