import { describe, expect, it } from 'vitest'

import { dayAndTime } from './time'

// The viewer's own time zone is checked in a browser by the demo E2E (tests-demo/deploy.spec.ts,
// run in Africa/Lagos): 11:00 UTC reads 12:00 there.
describe('dayAndTime', () => {
  it('reads as day, short month, year and a 24-hour time', () => {
    // Midday UTC is 5 Dec in every time zone from UTC-11 to UTC+11.
    expect(dayAndTime('2026-12-05T12:00:00Z')).toMatch(/^5 Dec 2026, \d{2}:\d{2}$/)
  })
})
