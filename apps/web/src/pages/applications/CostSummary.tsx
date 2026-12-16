import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useState } from 'react'

import { costFx, formatCostMoney, formatCostParts, type CostPeriod, type MapCosts, type PeriodFx } from '../../api/costmap'
import { useApi } from '../../app/context'
import { formatMoney } from '../../lib/currency'
import { Alert } from '../../components/ui'
import { useWorkspace } from '../Workspace'

// ADR-023 screen 2, "where the money goes" (stage 3 Task 9): every part of the account's bill
// for the period, in the order a person reads it, adding up to the total. Amounts are USD from
// the server, shown in the viewer's currency at the period's spend-weighted rate.

export const costsKey = (tenantId: string) => ['map-costs', tenantId] as const
export const appCostsKey = (tenantId: string, groupId: string) => ['map-application-costs', tenantId, groupId] as const
export const splitDataKey = (tenantId: string) => ['map-split-data', tenantId] as const

/** How often costs are read again while a newer map is being costed, and for how long. */
const POLL_MS = 10_000
const POLL_FOR_MS = 120_000

/** Every AWS connection's costs; read again while a newer map is being costed. */
export function useMapCosts(tenantId: string) {
  const api = useApi()
  const [since] = useState(() => Date.now())
  return useQuery({
    queryKey: costsKey(tenantId),
    queryFn: () => api.listMapCosts(tenantId),
    refetchInterval: (q) =>
      q.state.data?.some((c) => c.state === 'pending') && Date.now() - since < POLL_FOR_MS ? POLL_MS : false,
  })
}

/** Is AWS split cost data reaching us, and is the opt-in offered? */
export function useSplitData(tenantId: string) {
  const api = useApi()
  return useQuery({
    queryKey: splitDataKey(tenantId),
    queryFn: () => api.getSplitData(tenantId),
    enabled: tenantId !== '',
  })
}

/** The bill export is late when its newest day is more than this many days old. */
export const STALE_AFTER_DAYS = 3
const DAY_MS = 86_400_000

const utcDay = (iso: string) => Date.parse(`${iso}T00:00:00Z`)
const dayText = (ms: number, year = false) =>
  new Date(ms).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', ...(year ? { year: 'numeric' } : {}), timeZone: 'UTC' })

/** "Last 30 complete days (1 Nov to 30 Nov 2026)". */
export function periodText(p: CostPeriod): string {
  return `Last ${p.days.toLocaleString()} complete ${p.days === 1 ? 'day' : 'days'} (${dayText(utcDay(p.start))} to ${dayText(utcDay(p.through), true)})`
}

/** The newest bill day is `through + 1`; null while it is recent enough. */
export function staleSince(p: CostPeriod, now = Date.now()): string | null {
  const newest = utcDay(p.through) + DAY_MS
  const today = Math.floor(now / DAY_MS) * DAY_MS
  return today - newest > STALE_AFTER_DAYS * DAY_MS ? dayText(newest, true) : null
}

/** Formats a cost route's USD in the viewer's mode; USD alone when the period has no rate. */
export function useCostMoney(fx: PeriodFx | null) {
  const { me } = useWorkspace()
  const view = me?.preferredCurrencyView ?? 'both'
  const rate = costFx(fx)
  return {
    view,
    rate,
    money: (usd: string | number) => formatCostMoney(usd, rate, view),
  }
}

const CATEGORY: Record<string, string> = {
  Usage: 'Usage without a resource',
  Purchase: 'Purchases',
  Tax: 'Tax',
  Credit: 'Credits',
  Refund: 'Refunds',
  Discount: 'Discounts',
  Fee: 'Fees',
  Adjustment: 'Adjustments',
}

export interface SummaryLine {
  key: string
  label: string
  usd: number
  /** Shown under the "Not tied to a resource" heading. */
  notTied?: boolean
}

/** The server's buckets, in reading order. Together they are the account total. */
export function summaryLines(e: MapCosts): SummaryLine[] {
  const total = (xs: { costUsd: string }[]) => xs.reduce((n, x) => n + Number(x.costUsd), 0)
  return [
    { key: 'applications', label: 'Applications', usd: total(e.applications) },
    { key: 'shared', label: 'Shared', usd: total(e.shared) },
    { key: 'not-in-application', label: 'Not in an application', usd: Number(e.notInApplicationUsd ?? 0) },
    { key: 'data-transfer', label: 'Data transfer not tied to a resource', usd: total(e.dataTransferNotTied) },
    ...e.notTied.map((n) => ({
      key: `not-tied-${n.category ?? 'other'}`,
      label: CATEGORY[n.category ?? ''] ?? n.category ?? 'Other',
      usd: Number(n.costUsd),
      notTied: true,
    })),
    {
      key: 'not-found',
      label: 'Costed but not found on the map',
      usd: Number(e.costedNotDiscovered?.totalUsd ?? 0),
    },
  ]
}

export function CostSummary({
  tenantId,
  entry: e,
  label,
  currency,
}: {
  tenantId: string
  entry: MapCosts
  label: string
  currency: string
}) {
  const { money, view, rate } = useCostMoney(e.fx)
  const split = useSplitData(tenantId)
  const offered = split.data?.find((s) => s.connectionId === e.connectionId)?.offer ?? false
  if (e.state === 'no_bills') return <p className="text-secondary">Costs appear after your first bill export arrives.</p>
  if (!e.period || e.totalUsd === null) return null
  const lines = summaryLines(e)
  const notTied = lines.filter((l) => l.notTied)
  const stale = staleSince(e.period)
  const nf = e.costedNotDiscovered
  // Rounded together, so the rows shown add up to the total shown in every currency view.
  const shown = formatCostParts(
    lines.map((l) => l.usd),
    e.totalUsd,
    rate,
    view,
  )
  const text = new Map(lines.map((l, i) => [l.key, shown.parts[i]!]))
  const row = (l: SummaryLine) => (
    <tr key={l.key} className="border-t border-border">
      <th scope="row" className={l.notTied ? 'py-1.5 pr-3 pl-4 font-normal' : 'py-1.5 pr-3 font-normal'}>
        {l.label}
      </th>
      <td className="py-1.5 text-right tabular-nums">{text.get(l.key)}</td>
    </tr>
  )
  // Not a landmark of its own: the table's region below carries the connection's name.
  return (
    <section className="flex flex-col gap-2 rounded-sm border border-border bg-surface-2 p-4">
      <h3 className="font-medium">
        Where the money goes
      </h3>
      <p className="text-secondary">
        {periodText(e.period)}. The Overview shows this month so far, so its figures differ.
      </p>
      {e.state === 'pending' && <Alert tone="info">Updating costs…</Alert>}
      {stale && (
        <Alert tone="warning">No new bill data since {stale}. These figures may be out of date.</Alert>
      )}
      {e.reconciled === false && <Alert tone="warning">These totals don&apos;t add up yet. We&apos;re checking.</Alert>}
      <div className="overflow-x-auto" role="region" aria-label={`Where the money goes for ${label}`} tabIndex={0}>
        <table className="w-full text-left text-sm">
          <thead className="text-secondary">
            <tr>
              <th scope="col" className="py-1.5 pr-3 font-medium">
                Part
              </th>
              <th scope="col" className="py-1.5 text-right font-medium">
                Cost
              </th>
            </tr>
          </thead>
          <tbody>{lines.filter((l) => !l.notTied && l.key !== 'not-found').map(row)}</tbody>
          {notTied.length > 0 && (
            // Its own row group, so the heading's scope covers exactly these rows.
            <tbody>
              <tr className="border-t border-border">
                <th scope="rowgroup" colSpan={2} className="py-1.5 pr-3 font-normal">
                  Not tied to a resource
                </th>
              </tr>
              {notTied.map(row)}
            </tbody>
          )}
          <tbody>{lines.filter((l) => l.key === 'not-found').map(row)}</tbody>
          <tfoot>
            <tr className="border-t border-border-strong font-medium">
              <th scope="row" className="py-1.5 pr-3">
                Total for the last {e.period.days.toLocaleString()} complete {e.period.days === 1 ? 'day' : 'days'}
              </th>
              <td className="py-1.5 text-right tabular-nums">{shown.total}</td>
            </tr>
          </tfoot>
        </table>
      </div>
      {e.fxMissing ? (
        <p className="text-secondary">No {currency} rate for some days; amounts in USD.</p>
      ) : (
        rate &&
        view !== 'usd' && (
          <p className="text-secondary">
            Billed in USD; converted at about {rate.estimated ? '≈' : ''}
            {formatMoney(rate.rate, rate.currency)} per $ (average of daily rates).
          </p>
        )
      )}
      {offered && e.split.state !== 'on' && (
        <p>
          <Link to="/applications/split-data" className="text-link underline">
            Container and NAT gateway costs from AWS (optional)
          </Link>
        </p>
      )}
      {nf && nf.count > 0 && (
        <details>
          <summary className="cursor-pointer text-link">
            Costed but not found on the map ({nf.count.toLocaleString()})
          </summary>
          <p className="mt-1 text-secondary">
            Your bill has these, but the map does not show them. They may be deleted, in a Region we don&apos;t read, or
            a kind we don&apos;t draw yet.
          </p>
          <ul className="mt-1 flex flex-col gap-1">
            {nf.top.map((t) => (
              <li key={`${t.accountId}:${t.region}:${t.service}:${t.resourceId}:${t.label}`} className="flex flex-wrap justify-between gap-2">
                <span className="min-w-0 break-all">
                  {t.label}
                  <span className="text-secondary">
                    {' '}
                    ({[t.service, t.region].filter(Boolean).join(', ')})
                  </span>
                  {t.large && (
                    <span className="ml-2 rounded-sm bg-warning-soft px-1.5 text-xs text-warning-ink">Large</span>
                  )}
                </span>
                <span className="tabular-nums">{money(t.costUsd)}</span>
              </li>
            ))}
          </ul>
          {nf.count > nf.top.length && (
            <p className="mt-1 text-secondary">Showing the {nf.top.length.toLocaleString()} largest.</p>
          )}
        </details>
      )}
    </section>
  )
}
