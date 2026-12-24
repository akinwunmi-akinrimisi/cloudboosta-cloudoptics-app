import { useQuery } from '@tanstack/react-query'
import { ExternalLink } from 'lucide-react'
import { useId, type ReactNode } from 'react'

import type { Acceptance as View } from '../../api/deploy'
import { useApi } from '../../app/context'
import { Alert, Card, cx } from '../../components/ui'
import { shortDay } from '../applications/words'
import { JUDGE_A_MINIMUM, JUDGE_STATUS, STAFF } from './words'
import { StaffLayout, staffProblem } from './StaffLayout'

// Plan Task 35 over Task 38's route: the acceptance judges, counts only. Judge (a) passes only on
// 20 or more judged applications; below that it reads "not yet passed" whatever else came back.
// A failed weekly price check is a row that says so in words, with the critical colour as well
// (X7; WCAG 1.4.1).

const pct = (share: string | null) => (share === null ? STAFF.noValue : `${(Number(share) * 100).toFixed(1)}%`)

/** Judge (a)'s state as shown: never "passed" below the minimum. */
export function judgeAState(a: View['judgeA']): keyof typeof JUDGE_STATUS {
  return a.judged < JUDGE_A_MINIMUM ? 'not_yet_passed' : a.status
}

export function Acceptance() {
  const api = useApi()
  const q = useQuery({ queryKey: ['staff-acceptance'], queryFn: () => api.getAcceptance(), retry: false })
  return (
    <StaffLayout title={STAFF.acceptanceTitle}>
      <p className="text-sm text-secondary">{STAFF.acceptanceIntro}</p>
      {q.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {q.error && <Alert tone="error">{staffProblem(q.error)}</Alert>}
      {q.data && <Judges a={q.data} />}
    </StaffLayout>
  )
}

function Judge({ title, children }: { title: string; children: ReactNode }) {
  const id = useId()
  return (
    <Card>
      <section role="region" aria-labelledby={id} className="flex min-w-0 flex-col gap-2 text-sm">
        <h2 id={id} className="font-medium">
          {title}
        </h2>
        {children}
      </section>
    </Card>
  )
}

function Table({ label, head, children }: { label: string; head: string[]; children: ReactNode }) {
  return (
    <div className="overflow-x-auto" role="region" aria-label={STAFF.figures(label)} tabIndex={0}>
      <table aria-label={label} className="w-full text-left">
        <thead className="text-secondary">
          <tr>
            {head.map((h) => (
              <th key={h} scope="col" className="py-1 pr-3 font-medium">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  )
}

function Judges({ a }: { a: View }) {
  const state = judgeAState(a.judgeA)
  return (
    <>
      <Judge title={STAFF.judgeA}>
        <p>
          <span
            className={cx(
              'rounded-full px-2.5 py-0.5 text-xs font-medium',
              state === 'passed' ? 'bg-good-soft text-good-ink' : state === 'failed' ? 'bg-critical-soft text-critical-ink' : 'bg-surface-2 text-secondary',
            )}
          >
            {JUDGE_STATUS[state]}
          </span>
        </p>
        <p>{STAFF.judgeACounts(a.judgeA.within, a.judgeA.judged, a.judgeA.confirmed)}</p>
        <p className="text-secondary">{STAFF.judgeANeeds}</p>
      </Judge>
      <Judge title={STAFF.judgeA2}>
        {a.roundtrip.length === 0 ? (
          <p className="text-secondary">{STAFF.noRoundtrips}</p>
        ) : (
          <Table label={STAFF.judgeA2} head={[STAFF.colPair, STAFF.colMove, STAFF.colOption, STAFF.colPassed, STAFF.colError, STAFF.colRun]}>
            {a.roundtrip.map((r) => (
              <tr key={r.pair + r.runAt} className="border-t border-border">
                <th scope="row" className="py-1 pr-3 font-mono text-xs font-normal">
                  {r.pair}
                </th>
                <td className="py-1 pr-3">{r.move ?? STAFF.noValue}</td>
                <td className="py-1 pr-3 font-mono text-xs">{r.option ?? STAFF.noValue}</td>
                <td className="py-1 pr-3">{r.passed === null ? STAFF.passedNone : r.passed ? STAFF.passedYes : STAFF.passedNo}</td>
                <td className="py-1 pr-3">{pct(r.errorShare)}</td>
                <td className="py-1">{shortDay(r.runAt)}</td>
              </tr>
            ))}
          </Table>
        )}
      </Judge>
      <Judge title={STAFF.judgeB}>
        <p>{STAFF.judgeBCounts(a.backtest.reported, a.backtest.monthsInBand, a.backtest.monthsBanded, pct(a.backtest.meanAbsError))}</p>
        <p>{STAFF.judgeBHolds(a.backtest.stillHolds, a.backtest.noLongerHolds)}</p>
        <p className="text-secondary">{STAFF.judgeBSkipped(a.backtest.notEnoughHistory, a.backtest.notComparable, a.backtest.other)}</p>
      </Judge>
      <Judge title={STAFF.judgeC}>
        <p>{STAFF.judgeCCounts(a.computeOptimizer.agree, a.computeOptimizer.compared, a.computeOptimizer.comparedWorkloads)}</p>
        <p className="text-secondary">{STAFF.judgeCSkipped(a.computeOptimizer.skippedNotOptedIn, a.computeOptimizer.unread)}</p>
      </Judge>
      <Judge title={STAFF.judgeD}>
        <p>
          <a href={a.judgeD.ciUrl} target="_blank" rel="noopener noreferrer" className="text-link underline">
            {STAFF.judgeDLink} <ExternalLink size={12} aria-hidden="true" className="inline align-baseline" />
            <span className="sr-only">{STAFF.newTab}</span>
          </a>
        </p>
      </Judge>
      <Judge title={STAFF.priceTitle}>
        {a.priceChecks.length === 0 ? (
          <p className="text-secondary">{STAFF.priceNone}</p>
        ) : (
          <Table label={STAFF.priceTitle} head={[STAFF.colStatus, STAFF.colOption, STAFF.colRegion, STAFF.colRun, STAFF.colReason]}>
            {a.priceChecks.map((p) => (
              <tr key={p.optionId + p.region + p.runAt} className="border-t border-border bg-critical-soft text-critical-ink">
                <th scope="row" className="py-1 pr-3 font-semibold">
                  {STAFF.priceFailed}
                </th>
                <td className="py-1 pr-3 font-mono text-xs">{p.optionId}</td>
                <td className="py-1 pr-3 font-mono text-xs">{p.region}</td>
                <td className="py-1 pr-3">{shortDay(p.runAt)}</td>
                <td className="py-1 break-words">{p.reason}</td>
              </tr>
            ))}
          </Table>
        )}
      </Judge>
      <Judge title={STAFF.effortTitle}>
        {a.effortReports.length === 0 ? (
          <p className="text-secondary">{STAFF.noEffort}</p>
        ) : (
          <Table label={STAFF.effortTitle} head={[STAFF.colMove, STAFF.colEstimate, STAFF.colActual]}>
            {a.effortReports.map((e) => (
              <tr key={e.moveId + e.actualDays} className="border-t border-border">
                <th scope="row" className="py-1 pr-3 font-normal">
                  {e.moveId}
                </th>
                <td className="py-1 pr-3">{e.estimate ? STAFF.estimate(e.estimate.low, e.estimate.likely, e.estimate.high) : STAFF.noEstimate}</td>
                <td className="py-1">{e.actualDays}</td>
              </tr>
            ))}
          </Table>
        )}
      </Judge>
    </>
  )
}
