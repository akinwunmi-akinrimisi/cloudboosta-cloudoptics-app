import { useQuery } from '@tanstack/react-query'

import type { StaffRate, StaffRates } from '../../api/rates'
import { useApi } from '../../app/context'
import { Alert, Card, cx } from '../../components/ui'
import { dayWords, formatRate } from '../../lib/money'
import { num, RATES } from './rateWords'
import { StaffLayout, staffProblem } from './StaffLayout'

// The rate desk (ADR-010; PRD FR-FX-06 "days since update", FR-FX-07): the manual rate in force
// today for each currency and basis, and its age in working days, as the API counts them
// (fx/stale.py); the page works nothing out. A stale rate says so in words as well as colour
// (WCAG 1.4.1).

/** "Stale" or "Up to date", in the warning or good tokens. */
export function StaleBadge({ stale }: { stale: boolean }) {
  return (
    <span className={cx('inline-flex rounded-full px-2.5 py-0.5 text-xs font-medium', stale ? 'bg-warning-soft text-warning-ink' : 'bg-good-soft text-good-ink')}>
      {stale ? RATES.stale : RATES.fresh}
    </span>
  )
}

export function Rates() {
  const api = useApi()
  const q = useQuery({ queryKey: ['staff-rates'], queryFn: () => api.listStaffRates(), retry: false })
  return (
    <StaffLayout title={RATES.title} audit={false}>
      {q.isLoading && <p className="text-sm text-secondary">{RATES.loading}</p>}
      {q.error && <Alert tone="error">{staffProblem(q.error)}</Alert>}
      {q.data && <RateTable rates={q.data} />}
    </StaffLayout>
  )
}

const HEAD = [RATES.colCurrency, RATES.colRate, RATES.colDate, RATES.colBasis, RATES.colDays, RATES.colStatus]

function RateTable({ rates }: { rates: StaffRates }) {
  const stale = rates.rates.filter((r) => r.stale).length
  return (
    <>
      <p className="text-sm text-secondary">{RATES.intro(rates.staleAfter, dayWords(rates.today))}</p>
      {rates.rates.length === 0 ? (
        <p className="text-sm text-secondary">{rates.futureOnly > 0 ? RATES.noneInForce : RATES.none}</p>
      ) : (
        <Card>
          <div className="flex min-w-0 flex-col gap-2 text-sm">
            <p className={cx(stale > 0 && 'font-medium')}>{RATES.staleCount(stale)}</p>
            <div className="overflow-x-auto" role="region" aria-label={RATES.table} tabIndex={0}>
              <table aria-label={RATES.table} className="w-full text-left">
                <thead className="text-secondary">
                  <tr>
                    {HEAD.map((h) => (
                      <th key={h} scope="col" className="py-1 pr-3 font-medium">
                        {h}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rates.rates.map((r) => (
                    <Row key={`${r.currency}-${r.basis}`} rate={r} />
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </Card>
      )}
    </>
  )
}

function Row({ rate: r }: { rate: StaffRate }) {
  return (
    <tr className="border-t border-border">
      <th scope="row" className="py-1 pr-3 font-semibold">
        {r.currency}
      </th>
      <td className="py-1 pr-3 tabular-nums">{formatRate(r.rate)}</td>
      <td className="py-1 pr-3 whitespace-nowrap">{dayWords(r.rateDate)}</td>
      <td className="py-1 pr-3">{RATES.basis[r.basis]}</td>
      <td className="py-1 pr-3 tabular-nums">{num(r.workingDaysSinceUpdate)}</td>
      <td className="py-1">
        <StaleBadge stale={r.stale} />
      </td>
    </tr>
  )
}
