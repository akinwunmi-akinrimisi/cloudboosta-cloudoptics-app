import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { dayAndTime, instant, toMilliseconds } from './time'

// Each test reads in a fixed zone, so the expectations are literal: Africa/Lagos (UTC+1, no summer
// time, as the demo E2E), and Europe/London for summer time.
beforeEach(() => vi.stubEnv('TZ', 'Africa/Lagos'))
afterEach(() => vi.unstubAllEnvs())

describe('dayAndTime', () => {
  it("day, short month, year, 24-hour time and the zone, in the viewer's own zone", () => {
    expect(dayAndTime('2026-12-05T12:00:00Z')).toBe('5 Dec 2026, 13:00 GMT+1')
  })

  it('another viewer, another zone, with summer time named', () => {
    vi.stubEnv('TZ', 'Europe/London')
    expect(dayAndTime('2026-12-05T12:00:00Z')).toBe('5 Dec 2026, 12:00 GMT')
    expect(dayAndTime('2026-07-05T12:00:00Z')).toBe('5 Jul 2026, 13:00 BST')
  })

  it("the API's microseconds (Pydantic: 6 fraction digits)", () => {
    expect(dayAndTime('2026-12-16T09:00:33.481207Z')).toBe('16 Dec 2026, 10:00 GMT+1')
  })
})

describe("the API's times, cut to milliseconds", () => {
  // ECMA-262 defines Date parsing for its own format only (milliseconds, 3 digits); more digits are
  // implementation-defined. HTML's datetime allows 1 to 3 (WHATWG §2.3.5.4).
  it.each([
    ['2026-12-16T09:00:33.481207Z', '2026-12-16T09:00:33.481Z'],
    ['2026-12-16T09:00:33.000042+01:00', '2026-12-16T09:00:33.000+01:00'],
    ['2026-12-16T09:00:33.481Z', '2026-12-16T09:00:33.481Z'],
    ['2026-12-16T09:00:33Z', '2026-12-16T09:00:33Z'],
  ])('%s', (sent, cut) => {
    expect(toMilliseconds(sent)).toBe(cut)
  })

  it('as a Date', () => {
    expect(instant('2026-12-16T09:00:33.481207Z').toISOString()).toBe('2026-12-16T09:00:33.481Z')
  })
})
