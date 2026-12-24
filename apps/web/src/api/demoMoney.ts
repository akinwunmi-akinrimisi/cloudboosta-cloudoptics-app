/**
 * The demo's stand-in for the API's money rules (apps/api/src/cloudoptics/fx/shown.py): the
 * demo plays the server, so it converts here, exactly, in decimal: an amount times its rate,
 * a sum over days added unrounded, then rounded once, half to even, to the minor unit.
 */

import { addDec, decText, mulDec, parseDec, roundHalfEven, type Dec } from '../lib/decimal'
import { minorDigits, type Shown } from '../lib/money'
import type { RateBasis } from '../lib/currency'
import type { ShowItem } from '../lib/shownStore'

export { addDec, decText, mulDec, parseDec, roundHalfEven }

function money(d: Dec, currency: string): string {
  return decText(roundHalfEven(d, minorDigits(currency)))
}

/** One day's rate as the demo's rate book gives it (apps/api fx/book.ViewQuote). */
export interface DemoQuote {
  rate: string
  rateDate: string
  basis: RateBasis
  estimated: boolean
}

/** The demo's rate on a day for the reader's currency and basis; null when there is none. */
export type DemoRateOn = (day: string) => DemoQuote | null

/** Every day at one official rate (`rate` local per USD as a decimal string; null: no rate). */
export function oneRate(rate: string | null): DemoRateOn {
  const text = rate === null ? null : decText(roundHalfEven(parseDec(rate), 6))
  return (day) => (text === null ? null : { rate: text, rateDate: day, basis: 'official', estimated: false })
}

function only<T>(values: Set<T>): T | null {
  return values.size === 1 ? [...values][0]! : null
}

/**
 * The demo's answer to POST /fx/show (apps/api fx/shown.Shower): a sum over days takes each
 * day's rate, adds the products unrounded and rounds once; a day with spend and no rate leaves
 * the amount in USD. `rates` is the reader's rate book, or one official rate for every day.
 */
export function demoShow(items: ShowItem[], currency: string, rates: DemoRateOn | string | null, today: string): Shown[] {
  const on = typeof rates === 'function' ? rates : oneRate(rates)
  const zero = parseDec('0')
  return items.map((item): Shown => {
    const usd = 'days' in item ? item.days.reduce((t, [, v]) => addDec(t, parseDec(v)), zero) : parseDec(item.usd)
    const kind: Shown['kind'] = 'days' in item ? 'days' : item.usdOnly ? 'usd' : item.day ? 'day' : 'latest'
    const plain = { estimated: false, rate: null, rateDate: null, basis: null, noRate: false }
    if (kind === 'usd' || currency === 'USD') return { amount: money(usd, 'USD'), currency: 'USD', kind, ...plain }
    const missing: Shown = { amount: money(usd, 'USD'), currency: 'USD', kind, ...plain, noRate: true }
    if ('days' in item) {
      let local = zero
      let estimated = false
      let last: string | null = null
      const rates = new Set<string>()
      const bases = new Set<RateBasis>()
      for (const [day, v] of [...item.days].sort(([a], [b]) => a.localeCompare(b))) {
        const value = parseDec(v)
        const q = on(day)
        if (q === null) {
          // Half a cent or more of spend with no rate: the sum stays in USD (book.NOTHING).
          if (roundHalfEven(value, 2).units !== 0n) return missing
          continue
        }
        if (value.units === 0n) continue
        local = addDec(local, mulDec(value, parseDec(q.rate)))
        estimated ||= q.estimated
        rates.add(q.rate)
        bases.add(q.basis)
        last = day
      }
      return { amount: money(local, currency), currency, kind, estimated, rate: only(rates), rateDate: last, basis: only(bases), noRate: false }
    }
    const q = on(item.day ?? today)
    if (q === null) return missing
    if (item.move) {
      // Today's rate moved by `move` percent, kept to six places as the API keeps a rate.
      const moved = roundHalfEven(mulDec(parseDec(q.rate), addDec(parseDec('1'), mulDec(parseDec(String(item.move)), parseDec('0.01')))), 6)
      return { amount: money(mulDec(usd, moved), currency), currency, kind, estimated: q.estimated, rate: decText(moved), rateDate: q.rateDate, basis: q.basis, noRate: false }
    }
    return { amount: money(mulDec(usd, parseDec(q.rate)), currency), currency, kind, estimated: q.estimated, rate: q.rate, rateDate: q.rateDate, basis: q.basis, noRate: false }
  })
}

/**
 * The demo's cost map amount (apps/api costmap/local.py): `usd` (a decimal string) at the
 * period's one rate, rounded once; USD when the currency has no rate (`noRate`).
 */
export function demoCostShown(usd: string, currency: string, rate: string | null): Shown {
  return demoParts([], usd, currency, rate).total
}

/**
 * Rows and their total as the server's `share_out`: the total rounded once, half to even; each
 * row floored to whole minor units and the units left over to the largest remainders (the
 * earlier row on a tie); rows too far from the total to share out are each rounded alone.
 */
export function demoParts(rows: string[], total: string, currency: string, rate: string | null): { rows: Shown[]; total: Shown } {
  const converted = currency !== 'USD' && rate !== null
  const shows = converted ? currency : 'USD'
  const digits = minorDigits(shows)
  const r = converted ? parseDec(rate) : parseDec('1')
  const local = (usd: string) => mulDec(parseDec(usd), r)
  const shown = (amount: Dec): Shown => ({
    amount: decText(amount),
    currency: shows,
    kind: 'days',
    estimated: false,
    rate: converted ? decText(roundHalfEven(parseDec(rate), 6)) : null,
    rateDate: null,
    basis: converted ? 'official' : null,
    noRate: currency !== 'USD' && rate === null,
  })
  const whole = roundHalfEven(local(total), digits)
  const exact = rows.map(local)
  // Floor in minor units: units / 10^(scale - digits), towards minus infinity.
  const floor = (d: Dec): bigint => {
    const f = 10n ** BigInt(Math.max(d.scale - digits, 0))
    const scaled = d.scale >= digits ? d.units : d.units * 10n ** BigInt(digits - d.scale)
    const q = scaled / f
    return scaled % f !== 0n && scaled < 0n ? q - 1n : q
  }
  const floors = exact.map(floor)
  const left = whole.units - floors.reduce((a, b) => a + b, 0n)
  if (left < 0n || left > BigInt(rows.length)) {
    return { rows: exact.map((d) => shown(roundHalfEven(d, digits))), total: shown(whole) }
  }
  const remainder = (i: number) => addDec(exact[i]!, { units: -floors[i]!, scale: digits })
  const order = exact.map((_, i) => i).sort((a, b) => {
    const ra = remainder(a)
    const rb = remainder(b)
    const diff = addDec(rb, { units: -ra.units, scale: ra.scale })
    return diff.units > 0n ? 1 : diff.units < 0n ? -1 : a - b
  })
  for (const i of order.slice(0, Number(left))) floors[i]! += 1n
  return { rows: floors.map((units) => shown({ units, scale: digits })), total: shown(whole) }
}

// --- Deployment advice ranges (apps/api costmap/deploy_views.show_ranges) ----------------------

/** The keys whose value is a USD money range (`Range`); payback is months, never money. */
const RANGE_KEYS = new Set(['saving', 'oneOff', 'tuneSaving', 'afterTune', 'present', 'alt'])
/** USD figures and the twin the API fills with the reader's amount at today's rate. */
const TWINS: Record<string, string> = {
  presentMonthUsd: 'presentMonthShown',
  listMonthUsd: 'listMonthShown',
  effectiveMonthUsd: 'effectiveMonthShown',
  tunedPresentMonthUsd: 'tunedPresentMonthShown',
  monthUsd: 'monthShown',
  totalUsd: 'totalShown',
}

const less = (a: string, b: string) => {
  const d = addDec(parseDec(a), mulDec(parseDec(b), parseDec('-1')))
  return d.units < 0n
}

/**
 * Fills each range's `shown` and each USD figure's `…Shown` twin as the API does: today's rate
 * at the reader's basis (`rates`, or none: USD with `noRate`), each amount rounded once, half to
 * even, and the range held so p10 <= p50 <= p90. Mutates and returns `view`.
 */
export function demoShowRanges<T>(view: T, currency: string, rates: DemoRateOn | string | null, today: string): T {
  const one = (usd: string) => demoShow([{ usd }], currency, rates, today)[0]!
  const walk = (value: unknown): void => {
    if (Array.isArray(value)) return value.forEach(walk)
    if (!value || typeof value !== 'object') return
    const o = value as Record<string, unknown>
    for (const [key, v] of Object.entries(o)) {
      const twin = TWINS[key]
      if (twin !== undefined && (typeof v === 'string' || v === null)) o[twin] = v === null ? null : one(v)
      else if (RANGE_KEYS.has(key) && v && typeof v === 'object' && 'p50' in v) {
        const r = v as { p10: string; p50: string; p90: string; shown?: unknown }
        const [lo, mid, hi] = [one(r.p10), one(r.p50), one(r.p90)]
        const p10 = less(mid.amount, lo.amount) ? mid.amount : lo.amount
        const p90 = less(hi.amount, mid.amount) ? mid.amount : hi.amount
        r.shown = { currency: mid.currency, p10, p50: mid.amount, p90, estimated: mid.estimated, rate: mid.rate, rateDate: mid.rateDate, basis: mid.basis, noRate: mid.noRate }
      } else walk(v)
    }
  }
  walk(view)
  return view
}
