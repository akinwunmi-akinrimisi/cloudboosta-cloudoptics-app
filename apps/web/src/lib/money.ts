/**
 * Money as text, format only (PRD v2 CUR AC4, AC7; review B1).
 *
 * The API converts every amount and rounds it once, half to even, to the currency's ISO 4217
 * minor unit (apps/api/src/cloudoptics/fx/shown.py), and sends it as a decimal string. This
 * module lays that string out and never turns it into a number: `Intl.NumberFormat.format`
 * takes a decimal string as an exact decimal (ECMA-402 ToIntlMathematicalValue; MDN, read
 * 24 Dec 2026), so "15380.12" is shown as ₦15,380.12 with nothing multiplied or rounded here.
 */

import { BASIS_LABEL, type RateBasis } from './currency'

/** One amount as its reader sees it (the API's ShownMoney). */
export interface Shown {
  /** Decimal string, already rounded to `currency`'s minor unit ("15380.12", "-50.00"). */
  amount: string
  /** The reader's currency, or USD when it has no rate (`noRate`). */
  currency: string
  /** usd: a USD price as billed; latest: today's rate; day: the day's; days: a sum over days. */
  kind: 'usd' | 'latest' | 'day' | 'days'
  estimated: boolean
  /** Local per 1 USD, six places; null for USD, or a sum over days with several rates. */
  rate: string | null
  rateDate: string | null
  basis: RateBasis | null
  noRate: boolean
}

export interface MoneyFormat {
  /** "₦15.4K": for chart axes and tight tables only. */
  compact?: boolean
  /** "USD 0.0416" rather than "$0.0416": for prices AWS sets in USD, shown as exceptions. */
  code?: boolean
  locale?: string
}

/** ISO 4217 minor units that are not 2 (SIX, read 24 Dec 2026), as in fx/shown.py. */
const MINOR_DIGITS: Record<string, number> = {
  ...Object.fromEntries(
    ['BIF', 'CLP', 'DJF', 'GNF', 'ISK', 'JPY', 'KMF', 'KRW', 'PYG', 'RWF', 'UGX', 'UYI', 'VND', 'VUV', 'XAF', 'XOF', 'XPF'].map(
      (c) => [c, 0],
    ),
  ),
  ...Object.fromEntries(['BHD', 'IQD', 'JOD', 'KWD', 'LYD', 'OMR', 'TND'].map((c) => [c, 3])),
  CLF: 4,
  UYW: 4,
}

export function minorDigits(currency: string): number {
  return MINOR_DIGITS[currency] ?? 2
}

const DECIMAL = /^-?\d+(\.\d+)?$/
const formatters = new Map<string, Intl.NumberFormat>()

function formatter(currency: string, { compact = false, code = false, locale = 'en' }: MoneyFormat, digits: number) {
  const key = `${locale}|${currency}|${compact}|${code}|${digits}`
  let f = formatters.get(key)
  if (!f) {
    f = new Intl.NumberFormat(locale, {
      style: 'currency',
      currency,
      currencyDisplay: code ? 'code' : 'narrowSymbol',
      notation: compact ? 'compact' : 'standard',
      // Standard notation shows every digit sent (the API already rounded to the minor unit),
      // so nothing is rounded here.
      maximumFractionDigits: compact ? 1 : Math.max(digits, minorDigits(currency)),
      minimumFractionDigits: compact ? 0 : minorDigits(currency),
    })
    formatters.set(key, f)
  }
  return f
}

/** A decimal string in `currency`: "15380.12" → "₦15,380.12". Not a number: never converted. */
export function formatAmount(amount: string, currency: string, options: MoneyFormat = {}): string {
  if (!DECIMAL.test(amount)) throw new RangeError(`Not a decimal amount: ${amount}`)
  const digits = amount.includes('.') ? amount.length - amount.indexOf('.') - 1 : 0
  // A decimal string is an exact decimal to Intl.NumberFormat.format (ES2023).
  return formatter(currency, options, digits).format(amount as `${number}`)
}

/**
 * An amount as shown: "≈" before an estimated rate (CUR AC6), and "(no NGN rate)" after a USD
 * figure the reader's currency had no rate for (fail closed: never 0, never USD passed off).
 */
export function showMoney(s: Shown, wanted: string, options: MoneyFormat = {}): string {
  const text = formatAmount(s.amount, s.currency, options)
  if (s.noRate) return `${text} (no ${wanted} rate)`
  return s.estimated ? `≈${text}` : text
}

/** A rate as a decimal string, 2 to 6 places: "1500.500000" → "1,500.50". */
export function formatRate(rate: string, locale = 'en'): string {
  if (!DECIMAL.test(rate)) throw new RangeError(`Not a decimal rate: ${rate}`)
  return new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 6 }).format(rate as `${number}`)
}

/** A whole-number or decimal string as a plain number (for drawing bars, never for text). */
export function magnitude(amount: string): number {
  return Number(amount)
}

/** "5 Jul 2021": a date as the pages write it (UTC). */
export function dayWords(iso: string): string {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
}

/**
 * The tooltip of a converted amount (CUR AC6): "1 USD = NGN 1,500.50 on 5 Jul 2021: the day's
 * official rate (estimated)." A sum over days says each day took its own rate, and may give
 * the month's average (`average`, from GET /fx/view: words only, never used to convert).
 */
export function rateWords(currency: string, s: Shown, average: string | null = null): string {
  if (currency === 'USD') return 'Amounts are in US dollars, as billed.'
  if (s.kind === 'usd') return 'A price AWS sets in US dollars: shown as it is, not converted.'
  if (s.noRate) return `No ${currency} rate for ${s.kind === 'days' ? 'a day in the period' : 'this day'}: shown in USD.`
  const basis = s.basis ? BASIS_LABEL[s.basis] : 'rate'
  const estimated = s.estimated ? ' (estimated)' : ''
  if (s.kind === 'days') {
    // One rate for every day: that rate. Several: each day's own, with the average in words.
    if (s.rate) return `1 USD = ${currency} ${formatRate(s.rate)} on each day: the ${basis}${estimated}.`
    const avg = average ? `; average rate this month 1 USD = ${currency} ${formatRate(average)}` : ''
    return `Each day at its own ${basis}${estimated}${avg}.`
  }
  const which = s.kind === 'latest' ? "today's" : "the day's"
  const on = s.rateDate ? ` on ${dayWords(s.rateDate)}` : ''
  return `1 USD = ${currency} ${s.rate ? formatRate(s.rate) : '—'}${on}: ${which} ${basis}${estimated}.`
}
