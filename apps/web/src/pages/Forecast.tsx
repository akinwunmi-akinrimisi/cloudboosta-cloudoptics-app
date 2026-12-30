import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import type { Api } from '../api/types'
import { useApi } from '../app/context'
import type { CostChanges, CostContributor, CostForecast } from '../api/types'
import { Card, cx } from '../components/ui'
import { formatAmount, formatRate, type Shown } from '../lib/money'
import { rateTile, useCloudWords, useMoney } from './Workspace'

export const MAX_MOVE = 50
/** The stressed rate starts 15% weaker than today's (PRD v2 FXT AC6); the person can change it. */
export const STRESS = 15
/** What a reader calls the currency, for "15% more naira per dollar". */
const NOUN: Record<string, string> = { NGN: 'naira', GBP: 'pounds' }

function monthLabel(month: string): string {
  return new Date(`${month}-01T00:00:00Z`).toLocaleDateString('en-GB', { month: 'short', year: 'numeric', timeZone: 'UTC' })
}

function dayLabel(iso: string): string {
  return new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })
}

/** A signed decimal string as "+₦1.00" or "−₦1.00": the sign moved in front, nothing rounded. */
export function signedAmount(amount: string, format: (amount: string) => string): string {
  const negative = amount.startsWith('-')
  return `${negative ? '−' : '+'}${format(negative ? amount.slice(1) : amount)}`
}

/**
 * Forecast with an exchange-rate scenario (PRD US-3.2, FR-ANA-09): this month and the next three in USD, in the
 * viewer's currency at today's rate and at a rate moved by up to ±50%, and last month's change split into usage
 * and exchange-rate effects.
 */
export function ForecastPanel({ tenantId }: { tenantId: string }) {
  const api = useApi()
  const { money, shownOf } = useMoney()
  const [movement, setMovement] = useState(STRESS)
  const words = useCloudWords()
  const forecast = useQuery({ queryKey: ['cost-forecast', tenantId], queryFn: () => api.costForecast(tenantId) })
  const f = forecast.data
  if (!f || f.status === 'no_data' || !f.monthEnd) return null
  const ccy = f.currency
  const quote = f.quote && ccy !== 'USD' ? f.quote : null
  const rows = [
    { month: f.monthEnd.month, amount: f.monthEnd.forecast.amount, low: f.monthEnd.low, high: f.monthEnd.high, note: 'month end' },
    ...f.months.map((m) => ({ ...m, note: m.method === 'trend' ? 'trend' : 'run rate' })),
  ]
  // The scenario: today's rate moved by `movement` percent, converted and rounded by the API
  // (review B1); its rate as the API worked it out.
  const moved = quote ? (shownOf(rows[0]!.amount, { move: movement })?.rate ?? null) : null
  const rate = rateTile(ccy, { currency: ccy, basis: f.basis, quote: f.quote })
  const fm = f.monthEnd.forecast
  return (
    <Card className="p-5">
      <div className="mb-4">
        <h2 className="text-base font-semibold">Forecast</h2>
        <p className="text-xs text-muted">
          This month: month to date + the last {fm.runRateDays} days&apos; average ({money(fm.dailyRunRate)} a day) for the{' '}
          {fm.daysInMonth - fm.daysCovered} days left
          {fm.monthlyCharges > 0 && ` + ${money(fm.monthlyCharges)} of monthly charges still to be billed`}. Next months: the
          trend over the last {f.trendDays} days
          {f.monthlyChargesUsd > 0 && `, with ${money(f.monthlyChargesUsd)} a month of once-a-month charges such as ${words.awsOnly ? 'AWS Support' : 'support plans'}`}
          {f.taxShare > 0 && ` and tax at ${(f.taxShare * 100).toFixed(1)}%`}. Amortised, after credits.
        </p>
      </div>
      {quote ? (
        <div className="mb-4 flex flex-col gap-2 rounded-sm bg-surface-2 p-3 text-sm">
          <label htmlFor="fx-move" className="font-medium">
            {/* The formula, not just a direction (review r2 item 10): today's rate times 1 + the percent. */}
            Stressed rate:{' '}
            {movement === 0 ? `${ccy} unchanged` : `${Math.abs(movement)}% ${movement > 0 ? 'more' : 'fewer'} ${NOUN[ccy] ?? ccy} per dollar`}
          </label>
          <div className="flex items-center gap-3">
            <input
              id="fx-move"
              type="range"
              min={-MAX_MOVE}
              max={MAX_MOVE}
              step={1}
              value={movement}
              onChange={(e) => setMovement(Number(e.target.value))}
              className="w-full accent-accent"
            />
            <input
              type="number"
              aria-label="Movement in percent"
              min={-MAX_MOVE}
              max={MAX_MOVE}
              value={movement}
              onChange={(e) => setMovement(Math.max(-MAX_MOVE, Math.min(MAX_MOVE, Number(e.target.value) || 0)))}
              className="h-8 w-20 rounded-sm border border-border-strong bg-surface-1 px-2 text-right tabular-nums"
            />
            <span className="text-secondary">%</span>
          </div>
          <p className="text-xs text-secondary">
            {rate.value} today ({rate.note}); stressed 1 USD = {moved === null ? '…' : `${ccy} ${formatRate(moved)}`}. Positive:{' '}
            {ccy} buys fewer dollars, so the bill costs more in {ccy}.
          </p>
        </div>
      ) : (
        <p className="mb-4 text-xs text-secondary">{ccy === 'USD' ? 'Amounts in US dollars.' : rate.note}</p>
      )}
      <div className="overflow-x-auto" role="region" aria-label="Forecast by month" tabIndex={0}>
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-border text-left text-xs text-muted">
            <th className="py-2 font-medium">Month</th>
            <th className="py-2 text-right font-medium">USD</th>
            <th className="hidden py-2 text-right font-medium sm:table-cell">Range</th>
            {quote && <th className="py-2 text-right font-medium">{ccy} today</th>}
            {quote && <th className="py-2 text-right font-medium">{ccy} stressed</th>}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.month} className="border-b border-border last:border-0">
              <td className="py-2">
                {monthLabel(r.month)} <span className="text-xs text-muted">{r.note}</span>
              </td>
              <td className="py-2 text-right tabular-nums">{money(r.amount, 'usd')}</td>
              {/* The range in the reader's currency at today's rate (CUR AC4; review S4). */}
              <td className="hidden py-2 text-right text-xs text-muted tabular-nums sm:table-cell">
                {money(r.low)}–{money(r.high)}
              </td>
              {quote && <td className="py-2 text-right tabular-nums">{money(r.amount)}</td>}
              {quote && (
                <td className={cx('py-2 text-right tabular-nums', movement !== 0 && 'font-medium')}>
                  {money(r.amount, { move: movement })}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
      </div>
      {f.decomposition && <FxSplit d={f.decomposition} currency={ccy} usd={(v) => money(v, 'usd')} />}
    </Card>
  )
}

function FxSplit({
  d,
  currency,
  usd,
}: {
  d: NonNullable<CostForecast['decomposition']>
  currency: string
  usd: (v: number) => string
}) {
  // Every local figure here comes from the API as a decimal string, rounded once (review B1).
  const loc = (v: string) => formatAmount(v, currency)
  return (
    <div className="mt-4 border-t border-border pt-3 text-sm">
      <p className="font-medium">
        {monthLabel(d.month)} against {monthLabel(d.previousMonth)}
      </p>
      <p className="text-secondary">
        {usd(d.usd)} against {usd(d.previousUsd)} ({signedAmount(d.changeUsd, (v) => formatAmount(v, 'USD'))}).
        {currency !== 'USD' && d.usageEffect !== null && d.fxEffect !== null && d.local !== null && d.previousLocal !== null
          ? ` In ${currency}: ${loc(d.local)} against ${loc(d.previousLocal)}, ${signedAmount(d.usageEffect, loc)} from usage change and ${signedAmount(d.fxEffect, loc)} from FX change (each day at its own rate; average ${d.previousRate ? formatRate(d.previousRate) : '—'} then ${d.rate ? formatRate(d.rate) : '—'} ${currency} per USD).`
          : currency !== 'USD'
            ? ` No ${currency} rate for every day of both months, so no ${currency} split.`
            : ''}
      </p>
    </div>
  )
}

/** A change in percent with its sign. A change that is not zero never reads as zero. */
export function percentChange(percent: number, changed: boolean): string {
  if (changed && Math.abs(percent) < 1) return 'under 1%'
  return `${percent > 0 ? '+' : ''}${percent.toFixed(0)}%`
}

/**
 * FR-ANA-12's sentence in the viewer's currency: `amount` is the change as the API converted it
 * (each day at its own rate), shown without its sign since the verb carries it.
 */
export function changeSentence(c: CostContributor, amount: (s: Shown | null | undefined) => string): string {
  const where = c.region ? `${c.serviceName} in ${c.region}` : c.serviceName
  const pct = c.changePercent === null ? 'new this month' : percentChange(c.changePercent, c.changeUsd !== 0)
  const why = c.usageType ? ` mainly due to ${c.usageType}` : ''
  return `${where} ${c.changeUsd > 0 ? 'rose' : 'fell'} ${amount(unsigned(c.changeShown))} (${pct})${why}.`
}

/** A shown amount without its minus sign (a fall is worded, not signed). */
function unsigned(s: Shown | null | undefined): Shown | null | undefined {
  return s && s.amount.startsWith('-') ? { ...s, amount: s.amount.slice(1) } : s
}

/** The "What changed" query: the Overview starts it before the card is on the page. */
export function changesQuery(api: Api, tenantId: string, month: string | null) {
  return { queryKey: ['cost-changes', tenantId, month], queryFn: () => api.costChanges(tenantId, month) }
}

/** What changed (PRD FR-ANA-12): month to date against the same days last month, biggest rises and falls. */
/** Month to date against the same days last month; for an ended `month`, the whole month against the month before. */
export function WhatChanged({ tenantId, month = null }: { tenantId: string; month?: string | null }) {
  const api = useApi()
  const { show } = useMoney()
  const changes = useQuery(changesQuery(api, tenantId, month))
  const w: CostChanges | undefined = changes.data
  if (!w || w.status === 'no_data' || !w.current || !w.previous) return null
  // Past costs each day at its own rate, converted and rounded once by the API (CUR AC7).
  const change = w.changeShown
  const changeText = change ? signedAmount(change.amount, (a) => show({ ...change, amount: a })) : '—'
  const pct = w.previousUsd > 0 ? ` (${percentChange((100 * w.changeUsd) / w.previousUsd, w.changeUsd !== 0)})` : ''
  return (
    <Card className="p-5">
      <h2 className="text-base font-semibold">What changed</h2>
      <p className="mb-3 text-xs text-muted">
        {dayLabel(w.current.from)}–{dayLabel(w.current.to)} against {dayLabel(w.previous.from)}–{dayLabel(w.previous.to)} ·
        usage and purchases by service and region: {show(w.usdShown)}, {changeText}
        {pct}
      </p>
      {w.rises.length === 0 && w.falls.length === 0 ? (
        <p className="text-sm text-secondary">No service changed by more than USD 1.</p>
      ) : (
        <ul className="flex flex-col gap-2 text-sm">
          {[...w.rises, ...w.falls].map((c) => (
            <li key={`${c.serviceCode}:${c.region ?? ''}`} className="flex gap-2">
              <span aria-hidden className={cx('font-semibold', c.changeUsd > 0 ? 'text-critical-ink' : 'text-good-ink')}>
                {c.changeUsd > 0 ? '▲' : '▼'}
              </span>
              <span>{changeSentence(c, (s) => show(s))}</span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  )
}
