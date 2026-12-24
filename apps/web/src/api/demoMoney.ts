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

/**
 * The demo's answer to POST /fx/show: one rate for every day (`rate` local per USD as a
 * decimal string, or null when the currency has none).
 */
export function demoShow(items: ShowItem[], currency: string, rate: string | null, today: string): Shown[] {
  const basis: RateBasis = 'official'
  const r = rate === null ? null : parseDec(rate)
  const rateText = rate === null ? null : decText(roundHalfEven(parseDec(rate), 6))
  return items.map((item): Shown => {
    const usd = 'days' in item ? item.days.reduce((t, [, v]) => addDec(t, parseDec(v)), parseDec('0')) : parseDec(item.usd)
    const kind: Shown['kind'] = 'days' in item ? 'days' : item.usdOnly ? 'usd' : item.day ? 'day' : 'latest'
    const plain = { estimated: false, rate: null, rateDate: null, basis: null, noRate: false }
    if (kind === 'usd' || currency === 'USD') return { amount: money(usd, 'USD'), currency: 'USD', kind, ...plain }
    if (r === null) return { amount: money(usd, 'USD'), currency: 'USD', kind, ...plain, noRate: true }
    const day = 'days' in item ? (item.days.map(([d]) => d).sort().at(-1) ?? today) : (item.day ?? today)
    if (!('days' in item) && item.move) {
      // Today's rate moved by `move` percent, kept to six places as the API keeps a rate.
      const moved = roundHalfEven(mulDec(r, addDec(parseDec('1'), mulDec(parseDec(String(item.move)), parseDec('0.01')))), 6)
      return { amount: money(mulDec(usd, moved), currency), currency, kind, estimated: false, rate: decText(moved), rateDate: day, basis, noRate: false }
    }
    return { amount: money(mulDec(usd, r), currency), currency, kind, estimated: false, rate: rateText, rateDate: day, basis, noRate: false }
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
 * (`rate`, or none: USD with `noRate`), each amount rounded once, half to even, and the range
 * held so p10 <= p50 <= p90. Mutates and returns `view`.
 */
export function demoShowRanges<T>(view: T, currency: string, rate: string | null, today: string): T {
  const one = (usd: string) => demoShow([{ usd }], currency, rate, today)[0]!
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
