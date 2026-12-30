// The demo's answer to GET /v1/admin/fx/rates (apps/api fx/routes.staff_rates over fx/stale.py):
// the same working-day age, Monday to Friday in Lagos, and the same stale rule. The demo's rates
// are illustrative; two are set some days back so the page shows a stale currency and one at
// the limit.
import type { StaffRate, StaffRates } from './rates'

/** A rate more than this many working days old is stale (fx/stale.STALE_AFTER). */
export const STALE_AFTER = 3
const DAY_MS = 86_400_000
const LAGOS_DAY = new Intl.DateTimeFormat('en-CA', { timeZone: 'Africa/Lagos', year: 'numeric', month: '2-digit', day: '2-digit' })
/** Working days back each demo currency's rate was set (the rest are up to date). */
const DEMO_AGE: Record<string, number> = { GHS: 6, KES: 3 }

const at = (iso: string) => Date.parse(`${iso}T00:00:00Z`)
const iso = (ms: number) => new Date(ms).toISOString().slice(0, 10)
const workingDay = (ms: number) => ![0, 6].includes(new Date(ms).getUTCDay())

/** The date in Lagos at `now` (fx/stale.lagos_today): 23:30 UTC is already the next day there. */
export function lagosDay(now: Date): string {
  return LAGOS_DAY.format(now)
}

/** Working days after `from` up to and including `today` (fx/stale.working_days_since). */
export function workingDaysSince(from: string, today: string): number {
  let days = 0
  for (let ms = at(from) + DAY_MS; ms <= at(today); ms += DAY_MS) if (workingDay(ms)) days += 1
  return days
}

/** The latest working day `age` working days before `today` (the demo's rate dates). */
function setOn(today: string, age: number): string {
  let ms = at(today)
  while (!workingDay(ms) || workingDaysSince(iso(ms), today) < age) ms -= DAY_MS
  return iso(ms)
}

export function demoStaffRates(now: Date, rates: Record<string, number>): StaffRates {
  const today = lagosDay(now)
  const list = Object.keys(rates)
    .sort()
    .map((currency): StaffRate => {
      const rateDate = setOn(today, DEMO_AGE[currency] ?? 0)
      const days = workingDaysSince(rateDate, today)
      return {
        currency,
        rate: rates[currency]!.toFixed(6),
        rateDate,
        basis: 'official',
        workingDaysSinceUpdate: days,
        stale: days > STALE_AFTER,
      }
    })
  return { today, staleAfter: STALE_AFTER, rates: list, futureOnly: 0 }
}
