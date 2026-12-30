// Plain words for the staff Exchange rates page (ADR-010; PRD FR-FX-06 "days since update",
// FR-FX-07). They load with that lazy page only.

import { STAFF_NAV } from './navWords'

/** Counts use the same locale as the money formatter (lib/currency.ts). */
export const num = (n: number) => n.toLocaleString('en')

export const RATES = {
  title: STAFF_NAV.rates,
  loading: 'Loading…',
  intro: (staleAfter: number, today: string) =>
    `The rate in force for each currency and basis, set by Cloudoptics staff. A rate's age counts from its effective date, in working days (Monday to Friday, Lagos time) up to ${today}. A rate dated after ${today} is not shown until that date. A rate more than ${num(staleAfter)} working days old is stale: set a new one.`,
  none: 'No rate has been set by staff yet. A currency without one is shown as estimated, from the reference feed.',
  noneInForce: 'Only future-dated rates have been set: none is in force yet.',
  staleCount: (n: number) => (n === 0 ? 'Every rate is up to date.' : n === 1 ? '1 rate is stale.' : `${num(n)} rates are stale.`),
  table: 'Rates in force',
  colCurrency: 'Currency',
  colRate: 'Rate per 1 USD',
  colDate: 'Effective date',
  colBasis: 'Basis',
  colDays: 'Working days since update',
  colStatus: 'Status',
  basis: { official: 'Official', market: 'Market' },
  stale: 'Stale',
  fresh: 'Up to date',
}
