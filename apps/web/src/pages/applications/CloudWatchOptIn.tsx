import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useId, useRef, useState } from 'react'

import { exactUsd, type CloudWatchOptIn as OptIn } from '../../api/deploy'
import { useApi } from '../../app/context'
import { Dialog } from '../../components/overlay'
import { Alert, Button, cx } from '../../components/ui'
import { cloudWatchKey, failed, useCloudWatch } from './useDeploy'
import { OPT_IN, deployProblem, num, shortDay } from './words'

// ADR-024 §2.3 and Q14: the CloudWatch opt-in. Cloudoptics reads nothing until an admin accepts the
// exact charge the connection's own query plan comes to, at the price read from AWS on the date
// shown. The dialog is modal (APG): focus stays inside it and goes back to the button that opened
// it. Once on, it is where an admin raises this month's read limit (never lowers it).

const ten = 10

/** The smallest monthly read limit the API sets (profile_jobs.MIN_CAP). */
const MIN_CAP = 1000

export function CloudWatchOptIn({
  tenantId,
  connectionId,
  isAdmin,
  className,
}: {
  tenantId: string
  connectionId: string
  isAdmin: boolean
  className?: string
}) {
  const query = useCloudWatch(tenantId, connectionId)
  const trigger = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState(false)
  const [said, setSaid] = useState('')
  if (failed(query)) return <Alert tone="error">{deployProblem(query.error)}</Alert>
  if (!query.data) return null
  const info = query.data
  return (
    <div className={cx('flex flex-col gap-2 text-sm', className)}>
      <div>
        <Button ref={trigger} variant="secondary" aria-haspopup="dialog" onClick={() => setOpen(true)}>
          {info.accepted ? OPT_IN.entryOn : OPT_IN.entry}
        </Button>
      </div>
      <p aria-live="polite" className="min-h-5 text-secondary">
        {said || (info.accepted && info.acceptedAt ? OPT_IN.accepted(shortDay(info.acceptedAt)) : '')}
      </p>
      <Dialog open={open} onClose={() => setOpen(false)} title={OPT_IN.title} trigger={trigger}>
        <OptInBody
          tenantId={tenantId}
          connectionId={connectionId}
          info={info}
          isAdmin={isAdmin}
          onClose={() => setOpen(false)}
          onSaid={setSaid}
        />
      </Dialog>
    </div>
  )
}

function OptInBody({
  tenantId,
  connectionId,
  info,
  isAdmin,
  onClose,
  onSaid,
}: {
  tenantId: string
  connectionId: string
  info: OptIn
  isAdmin: boolean
  onClose: () => void
  onSaid: (text: string) => void
}) {
  const api = useApi()
  const qc = useQueryClient()
  const [understood, setUnderstood] = useState(false)
  const [cap, setCap] = useState(String(info.capMetrics))
  const whyId = useId()
  const capId = useId()
  const stored = (next: OptIn) => {
    qc.setQueryData(cloudWatchKey(tenantId, connectionId), next)
    void qc.invalidateQueries({ queryKey: ['deploy-profile', tenantId] })
  }
  const accept = useMutation({
    mutationFn: () => api.acceptCloudWatch(tenantId, connectionId),
    onSuccess: (next) => {
      stored(next)
      onSaid(OPT_IN.accepted(shortDay(next.acceptedAt ?? new Date().toISOString())))
      onClose()
    },
  })
  const raise = useMutation({
    mutationFn: (n: number) => api.raiseCloudWatchLimit(tenantId, connectionId, n),
    onSuccess: (next) => {
      stored(next)
      setCap(String(next.capMetrics))
      onSaid(OPT_IN.saved)
    },
  })

  const priced = info.couldntPrice === null && info.monthUsd !== null && info.firstBuildUsd !== null
  const capNumber = Number(cap)
  // As the API (deploy_routes.LIMIT_FACTOR, profile_jobs.MIN_CAP): ten times the planned monthly
  // reads, counted as at least the 1,000 floor of the cap, so a tiny plan can still be raised.
  const maxCap = Math.max(info.monthlyMetrics, MIN_CAP) * ten
  const capOk = Number.isInteger(capNumber) && capNumber > info.capMetrics && capNumber <= maxCap
  const capTouched = cap !== String(info.capMetrics)
  const capError = isAdmin && capTouched && !capOk ? OPT_IN.capInvalid(num(info.capMetrics), num(maxCap)) : null
  const noteId = `${capId}-note`
  const errorId = `${capId}-error`
  const raiseWhy = [noteId, capError ? errorId : null].filter(Boolean).join(' ')
  // Why Accept is off, in words next to it (a disabled control says why).
  const reason = !isAdmin ? OPT_IN.adminOnly : !priced ? (info.couldntPrice ?? OPT_IN.couldntRead) : !understood ? OPT_IN.needCheckbox : null

  return (
    <div className="mt-3 flex flex-col gap-4 text-sm">
      <p>{OPT_IN.intro}</p>
      <dl className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 gap-y-2">
        <dt>{OPT_IN.firstBuild}</dt>
        <dd className="text-right font-medium tabular-nums">{info.firstBuildUsd !== null ? exactUsd(info.firstBuildUsd) : '—'}</dd>
        <dt>{OPT_IN.month}</dt>
        <dd className="text-right font-medium tabular-nums">{info.monthUsd !== null ? exactUsd(info.monthUsd) : '—'}</dd>
        <dt>{OPT_IN.priceDate}</dt>
        <dd className="text-right tabular-nums">{info.priceDate ? shortDay(info.priceDate) : '—'}</dd>
        <dt>{OPT_IN.limit}</dt>
        <dd className="text-right tabular-nums">{OPT_IN.reads(info.capMetrics)}</dd>
      </dl>
      <p className="text-secondary">{OPT_IN.dollars}. {OPT_IN.limitHow}</p>

      {!info.accepted && priced && (
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-1" checked={understood} disabled={!isAdmin} onChange={(e) => setUnderstood(e.target.checked)} />
          <span>{OPT_IN.checkbox(exactUsd(info.monthUsd!))}</span>
        </label>
      )}

      {info.accepted && (
        <div className="flex flex-col gap-2">
          <label htmlFor={capId} className="font-medium">
            {OPT_IN.raiseLabel}
          </label>
          <div className="flex flex-wrap items-center gap-2">
            <input
              id={capId}
              type="number"
              inputMode="numeric"
              min={info.capMetrics}
              max={maxCap}
              value={cap}
              disabled={!isAdmin}
              aria-invalid={capError ? true : undefined}
              aria-describedby={raiseWhy}
              className="h-9 w-36 max-w-full rounded-sm border border-border-strong bg-surface-1 px-2 text-primary"
              onChange={(e) => setCap(e.target.value)}
            />
            <Button disabled={!isAdmin || !capOk || raise.isPending} aria-describedby={raiseWhy} onClick={() => raise.mutate(capNumber)}>
              {OPT_IN.raiseButton}
            </Button>
          </div>
          <p id={noteId} className="text-secondary">
            {OPT_IN.raiseNote} {!isAdmin && OPT_IN.adminOnly}
          </p>
          {capError && (
            <p id={errorId} className="text-critical-ink">
              {capError}
            </p>
          )}
          {raise.error && <Alert tone="error">{deployProblem(raise.error)}</Alert>}
        </div>
      )}

      {accept.error && <Alert tone="error">{deployProblem(accept.error)}</Alert>}
      {reason && !info.accepted && (
        <p id={whyId} className="text-secondary">
          {reason}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2">
        {!info.accepted && (
          <Button disabled={reason !== null || accept.isPending} aria-describedby={reason ? whyId : undefined} onClick={() => accept.mutate()}>
            {OPT_IN.accept}
          </Button>
        )}
        <Button variant="secondary" onClick={onClose}>
          {info.accepted ? OPT_IN.close : OPT_IN.cancel}
        </Button>
      </div>
    </div>
  )
}
