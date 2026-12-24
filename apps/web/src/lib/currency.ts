/**
 * The reader's currency and rate types (docs/08 §2.2, PRD v2 CUR). Amounts are laid out by
 * lib/money.ts.
 *
 * Costs are stored in USD. The API converts and rounds every amount for the reader
 * (apps/api fx/shown.py); the web only lays out the strings it sends (lib/money.ts) and never
 * multiplies by a rate (lib/noRateMaths.test.ts).
 */

// --- Your currency (PRD v2 CUR) ---------------------------------------------------------------

/** The currencies a person can read every amount in (CUR AC1); everyone starts on USD (AC2). */
export type ViewCurrency = 'USD' | 'NGN' | 'GBP'
export const VIEW_CURRENCIES: readonly ViewCurrency[] = ['USD', 'NGN', 'GBP']
export type RateBasis = 'official' | 'market' | 'paid'

/** Local currency per 1 USD on a day, with where it comes from (CUR AC6). A decimal string. */
export interface ViewQuote {
  rate: string
  rateDate: string
  basis: RateBasis
  source: 'manual' | 'feed' | 'paid'
  /** Carried forward from an earlier day, from the feed, or a market rate standing in. */
  estimated: boolean
}

/** A month's average rate: for the tooltip's "average rate this month" only, never to convert. */
export interface MonthRate {
  month: string
  from: string
  to: string
  rate: string | null
  estimated: boolean
  basis: RateBasis | null
  weighted: boolean
}

/** The rates for the viewer's currency (GET /fx/view). A USD view has no days or months. */
/**
 * A month's bill at the rate the workspace paid against each day's official rate (FXT AC4):
 * `gap` is in the view's currency, rounded once by the API, positive when the rate paid cost
 * more; null without an official rate for a day with spend. Decimal strings (review B1);
 * `officialRate` is the month's average, for words only.
 */
export interface RateGap {
  month: string
  paidRate: string
  officialRate: string | null
  usd: string
  gap: string | null
  estimated: boolean
}

export interface RateView {
  currency: ViewCurrency
  basis: RateBasis
  /** The bases this view offers: rate paid, official and market once a rate paid exists (FXT AC3). */
  bases: RateBasis[]
  latest: ViewQuote | null
  days: { date: string; quote: ViewQuote | null }[]
  months: MonthRate[]
  /** Months with a rate paid, in the paid-in currency's view only (FXT AC4). */
  gaps?: RateGap[]
}

export const BASIS_LABEL: Record<RateBasis, string> = {
  official: 'official rate',
  market: 'market rate',
  paid: 'rate you paid',
}

