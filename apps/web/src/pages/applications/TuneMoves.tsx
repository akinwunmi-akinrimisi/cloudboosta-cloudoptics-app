import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useId, useRef, useState } from 'react'

import { rangeTable, type DisplayRange, type MoveCard } from '../../api/deploy'
import { useApi } from '../../app/context'
import { Alert, Button, Card, cx } from '../../components/ui'
import { FixLink } from './FixLink'
import { failed, movesKey, useMoves } from './useDeploy'
import { useDeployMoney } from './useDeployMoney'
import {
  CONFIDENCE_TEXT,
  DEPLOY,
  EFFECT_MARK,
  EFFECT_TEXT,
  MOVE_STATUS,
  TUNE,
  deployProblem,
  effortText,
  paybackText,
  rangeCells,
  savingText,
  shortDay,
} from './words'

// ADR-024 §10, screen 2: M13 to M23, one card per move in the API's order. Money is shown as a
// range through `rangeTable` (S44); the total row is the API's own total, never a sum of the
// rows' low or high amounts. "Mark as done" only records (AC8).

export function TuneMoves({
  tenantId,
  groupId,
  connectionId,
  canWrite,
  hasDayRate,
}: {
  tenantId: string
  groupId: string
  connectionId: string
  canWrite: boolean
  hasDayRate: boolean
}) {
  const moves = useMoves(tenantId, groupId)
  const titleId = useId()
  const { view, fx } = useDeployMoney(tenantId, connectionId)
  if (failed(moves)) {
    return (
      <Card>
        <Alert tone="error">{deployProblem(moves.error)}</Alert>
      </Card>
    )
  }
  if (!moves.data) return null
  const data = moves.data
  const all = data.workloads.flatMap((w) => w.moves.map((m) => ({ w, m })))
  const withSaving = all.filter((x) => x.m.saving !== null)
  const table = rangeTable(
    withSaving.map((x) => x.m.saving!),
    data.totals ? data.totals.tuneSaving : null,
    view,
    fx,
  )
  const shown = new Map(withSaving.map((x, i) => [x.m.moveId + x.w.workloadId, table.rows[i]!]))
  const multiple = data.workloads.length > 1
  return (
    <Card>
      <section role="region" aria-labelledby={titleId} className="flex flex-col gap-4">
        <div>
          <h2 id={titleId} className="font-medium">
            {DEPLOY.tuneTitle}
          </h2>
          <p className="text-sm text-secondary">{DEPLOY.tuneIntro}</p>
        </div>
        {data.gate.status !== 'passed' && <Alert tone="info">{data.gate.message || TUNE.gateFailed}</Alert>}
        {all.length === 0 && <p className="text-sm text-secondary">{TUNE.empty}</p>}
        {withSaving.length > 0 && (
          <SavingTable
            rows={withSaving.map((x, i) => ({
              label: multiple ? `${x.m.title} (${x.w.label})` : x.m.title,
              range: table.rows[i]!,
              counted: x.m.status === 'recommended',
            }))}
            total={table.total}
          />
        )}
        {data.workloads.map((w) => (
          <div key={w.workloadId} className="flex min-w-0 flex-col gap-3">
            {multiple && <h3 className="font-medium break-words">{w.label}</h3>}
            {w.moves.map((m) => (
              <Move
                key={m.moveId}
                tenantId={tenantId}
                groupId={groupId}
                workloadId={w.workloadId}
                m={m}
                canWrite={canWrite}
                hasDayRate={hasDayRate}
                range={shown.get(m.moveId + w.workloadId) ?? null}
              />
            ))}
          </div>
        ))}
      </section>
    </Card>
  )
}

function SavingTable({ rows, total }: { rows: { label: string; range: DisplayRange; counted: boolean }[]; total: DisplayRange | null }) {
  const id = useId()
  return (
    <div>
      <div className="overflow-x-auto" role="region" aria-label={DEPLOY.savingTableName} tabIndex={0}>
        <table aria-labelledby={id} className="w-full text-left text-sm">
          <caption id={id} className="sr-only">
            {DEPLOY.savingTableCaption}
          </caption>
          <thead className="text-secondary">
            <tr>
              <th scope="col" className="py-2 pr-3 font-medium">{DEPLOY.colMove}</th>
              <th scope="col" className="py-2 pr-3 font-medium">{DEPLOY.colLow}</th>
              <th scope="col" className="py-2 pr-3 font-medium">{DEPLOY.colLikely}</th>
              <th scope="col" className="py-2 font-medium">{DEPLOY.colHigh}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.label} className="border-t border-border align-top">
                <th scope="row" className="py-2 pr-3 font-normal break-words">
                  {r.label}
                  {!r.counted && <span className="block text-xs text-secondary">({DEPLOY.notInTotalShort})</span>}
                </th>
                <Cells range={r.range} />
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {total && (
        // Its own line, from the API's total over every draw: not a column total (S44, X17).
        <p data-testid="tune-total" className="mt-3 rounded-sm bg-surface-2 p-3 font-medium break-words">
          {DEPLOY.totalLine(savingText(total))}
        </p>
      )}
    </div>
  )
}

function Cells({ range }: { range: DisplayRange }) {
  const [lo, mid, hi] = rangeCells(range)
  return (
    <>
      <td className="py-2 pr-3 tabular-nums break-words">{lo}</td>
      <td className="py-2 pr-3 tabular-nums break-words">{mid}</td>
      <td className="py-2 tabular-nums break-words">{hi}</td>
    </>
  )
}

function Move({
  tenantId,
  groupId,
  workloadId,
  m,
  canWrite,
  hasDayRate,
  range,
}: {
  tenantId: string
  groupId: string
  workloadId: string
  m: MoveCard
  canWrite: boolean
  hasDayRate: boolean
  range: DisplayRange | null
}) {
  const api = useApi()
  const qc = useQueryClient()
  const whyId = useId()
  const [copied, setCopied] = useState<'yes' | 'failed' | null>(null)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => () => clearTimeout(timer.current), [])
  const mark = useMutation({
    mutationFn: (done: boolean) => api.markDone(tenantId, groupId, m.moveId, workloadId, done),
    onSuccess: () => qc.invalidateQueries({ queryKey: movesKey(tenantId, groupId) }),
  })
  const checked = m.status === 'couldnt_check' || m.status === 'couldnt_price'
  const hasDetails = m.pillars.length > 0 || m.steps.length > 0 || m.iac !== null || m.rollback.length > 0 || m.sources.length > 0
  const copy = async () => {
    if (m.iac === null) return
    clearTimeout(timer.current)
    try {
      await navigator.clipboard.writeText(m.iac)
      setCopied('yes')
    } catch {
      setCopied('failed')
    }
    timer.current = setTimeout(() => setCopied(null), 4000)
  }
  return (
    <article className="min-w-0 rounded-sm border border-border p-4 text-sm" aria-labelledby={`${whyId}-t`}>
      <div className="flex flex-wrap items-center gap-2">
        <h3 id={`${whyId}-t`} className="font-medium break-words">
          {m.title}
        </h3>
        {/* The status is words, never colour alone. */}
        <span className={cx('rounded-full px-2.5 py-0.5 text-xs font-medium', m.status === 'recommended' ? 'bg-good-soft text-good-ink' : 'bg-surface-2 text-secondary')}>
          {MOVE_STATUS[m.status]}
        </span>
        {m.done && <span className="rounded-full bg-accent-soft px-2.5 py-0.5 text-xs font-medium text-primary">{DEPLOY.markedDone}</span>}
      </div>
      {m.reason && <p className="mt-1 break-words text-secondary">{m.reason}</p>}
      {checked && m.fix && (
        <p className="mt-1">
          <FixLink fix={m.fix} canAnswer={canWrite} />
        </p>
      )}
      {!checked && range && <p className="mt-2 break-words">{TUNE.savingLine(savingText(range))}</p>}
      {!checked && range && m.status !== 'recommended' && <p className="mt-1 text-secondary">{DEPLOY.notInTotal}</p>}
      {!checked && m.effortDays && <p className="mt-1 break-words">{effortText(m.effortDays)}</p>}
      {!checked && m.saving && (
        <p className="mt-1 break-words">
          {m.payback ? (
            paybackText(m.payback)
          ) : hasDayRate ? null : (
            <Link to="/settings" search={{ section: 'preferences' }} className="text-link underline">
              {DEPLOY.dayRateLink}
            </Link>
          )}
        </p>
      )}
      {m.confidence && <p className="mt-1">{CONFIDENCE_TEXT[m.confidence]}</p>}
      {m.beforeYouMove.length > 0 && (
        <div className="mt-2">
          <p className="font-medium">{TUNE.beforeTitle}</p>
          <ul className="list-disc pl-5">
            {m.beforeYouMove.map((b) => (
              <li key={b}>{b}</li>
            ))}
          </ul>
        </div>
      )}
      {hasDetails && !checked && (
        <details className="mt-3">
          <summary className="cursor-pointer text-link underline">{TUNE.details}</summary>
          <div className="mt-2 flex min-w-0 flex-col gap-3">
            {m.pillars.length > 0 && (
              <div className="overflow-x-auto" role="region" aria-label={`${TUNE.pillarsTitle}: ${m.title}`} tabIndex={0}>
                <table aria-label={TUNE.pillarsTitle} className="w-full text-left">
                  <thead className="text-secondary">
                    <tr>
                      <th scope="col" className="py-1 pr-3 font-medium">{TUNE.pillarHeader}</th>
                      <th scope="col" className="py-1 pr-3 font-medium">{TUNE.effectHeader}</th>
                      <th scope="col" className="py-1 font-medium">{TUNE.reasonHeader}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {m.pillars.map((p) => (
                      <tr key={p.pillar} className="border-t border-border align-top">
                        <th scope="row" className="py-1 pr-3 font-normal">{p.pillar}</th>
                        <td className="py-1 pr-3">
                          <span aria-hidden="true">{EFFECT_MARK[p.effect]} </span>
                          {EFFECT_TEXT[p.effect]}
                        </td>
                        <td className="py-1 break-words">{p.reason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {m.waIds.length > 0 && (
              <p>
                {TUNE.waTitle}:{' '}
                {m.waIds.map((w, i) => (
                  <span key={w.id}>
                    {i > 0 && ', '}
                    <a href={w.url} className="text-link underline" target="_blank" rel="noreferrer">
                      {w.id}
                    </a>
                  </span>
                ))}
              </p>
            )}
            {m.steps.length > 0 && (
              <div>
                <p className="font-medium">{TUNE.stepsTitle}</p>
                <ol aria-label={TUNE.stepsTitle} className="list-decimal pl-5">
                  {m.steps.map((s) => (
                    <li key={s}>{s}</li>
                  ))}
                </ol>
              </div>
            )}
            {m.iac !== null && (
              <div className="min-w-0">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-medium">{TUNE.iacTitle}</p>
                  <Button variant="secondary" className="h-8" aria-label={`${TUNE.copy} the template for ${m.title}`} onClick={() => void copy()}>
                    {TUNE.copy}
                  </Button>
                </div>
                <pre className="mt-1 max-w-full overflow-x-auto rounded-sm bg-code-bg p-3 text-xs text-code-text" tabIndex={0}>
                  {m.iac}
                </pre>
                <p aria-live="polite" className="min-h-5 text-secondary">
                  {copied === 'yes' ? TUNE.copied : copied === 'failed' ? TUNE.copyFailed : ''}
                </p>
              </div>
            )}
            {m.rollback.length > 0 && (
              <div>
                <p className="font-medium">{TUNE.rollbackTitle}</p>
                <ul className="list-disc pl-5">
                  {m.rollback.map((s) => (
                    <li key={s}>{s}</li>
                  ))}
                </ul>
              </div>
            )}
            {m.sources.length > 0 && (
              <div>
                <p className="font-medium">{TUNE.sourcesTitle}</p>
                <ul className="list-disc pl-5">
                  {m.sources.map((s) => (
                    <li key={s.url} className="break-words">
                      <a href={s.url} className="text-link underline" target="_blank" rel="noreferrer">
                        {s.title}
                      </a>{' '}
                      <span className="text-secondary">{TUNE.readOn(shortDay(s.readOn))}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </details>
      )}
      {!checked && m.status !== 'listed' && m.status !== 'blocked' && (
        <div className="mt-3 flex flex-col gap-1">
          <div>
            <Button
              variant="secondary"
              disabled={!canWrite || mark.isPending}
              aria-describedby={`${whyId}-why`}
              aria-label={`${m.done ? DEPLOY.markUndone : DEPLOY.markDone}: ${m.title}`}
              onClick={() => mark.mutate(!m.done)}
            >
              {m.done ? DEPLOY.markUndone : DEPLOY.markDone}
            </Button>
          </div>
          <p id={`${whyId}-why`} className="text-xs text-secondary">
            {canWrite ? DEPLOY.doneNote : DEPLOY.viewerCannotMark}
          </p>
          {mark.error && <Alert tone="error">{deployProblem(mark.error)}</Alert>}
        </div>
      )}
    </article>
  )
}
