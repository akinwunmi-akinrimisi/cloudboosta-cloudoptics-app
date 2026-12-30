import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import { useApi } from '../app/context'
import { ApiError, type Connection, type PeriodReload, type ReloadStatus } from '../api/types'
import { useEscapeToClose } from '../components/overlay'
import { Alert, Button } from '../components/ui'
import type { Provider } from '../lib/providers'
import { providerOf } from '../lib/providers'

const OUTCOME: Record<PeriodReload['outcome'], string> = {
  reloaded: 'Reloaded',
  unchanged: 'Unchanged (the bills read the same)',
  failed: 'Failed',
  not_in_bucket: 'Not in the export',
}

/** Where each provider's bills come from, and how a missing month gets there. */
function billSource(c: Connection): { from: string; reread: string; missing: string | null } {
  const p: Provider = providerOf(c.provider)
  if (p === 'gcp') {
    return {
      from: 'your billing export in BigQuery',
      reread: 'reads the bills for this billing account again from your billing export in BigQuery',
      missing: 'Months before the export was turned on are not in it.',
    }
  }
  if (p === 'azure') {
    const where = c.curBucket ? ` (${c.curBucket})` : ''
    return {
      from: 'your FOCUS cost export in Azure Blob Storage',
      reread: `reads the bills for this connection again from your FOCUS cost export in Azure Blob Storage${where}, the latest run of each month`,
      missing:
        'Months before the export was created are not in the container. In Cost Management you can run the export for an earlier month, then reload.',
    }
  }
  if (p === 'digitalocean') {
    return {
      from: 'DigitalOcean',
      reread: 'reads this team’s invoices again from DigitalOcean',
      missing: null,
    }
  }
  return {
    from: 'your S3 bucket',
    reread: `reads the bills for this account again from your S3 bucket (${c.curBucket ?? ''}), the latest version AWS delivered for each month`,
    missing:
      'Months before the export was created are not in the bucket. AWS can fill them in: open a support case (Billing) and ask for a backfill of the Data Export into the same bucket, then reload.',
  }
}

function monthName(month: string): string {
  return new Date(`${month}-01T00:00:00Z`).toLocaleDateString('en-GB', { month: 'long', year: 'numeric', timeZone: 'UTC' })
}

function timeOf(iso: string): string {
  return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

/** This month and the 12 before it, newest first (YYYY-MM). */
function recentMonths(): string[] {
  const now = new Date()
  return Array.from({ length: 13 }, (_, i) =>
    new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - i, 1)).toISOString().slice(0, 7),
  )
}

/** What a reload changes: the cost views and the recommendations. */
const REFRESH_AFTER = [
  'cost-months',
  'cost-daily',
  'cost-breakdown',
  'cost-changes',
  'cost-summary',
  'cost-forecast',
  'recommendations',
  'recommendation-summary',
]

const running = (s: ReloadStatus | undefined) => s?.status === 'queued' || s?.status === 'running'

/** Admins: read a connection's bills again from its export (all months, or one), with progress and the result per month. */
export function ReloadBills({ connection: c, tenantId }: { connection: Connection; tenantId: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const [period, setPeriod] = useState('')
  const trigger = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  useEscapeToClose(open, () => setOpen(false), trigger, panel)
  const refreshCosts = () => {
    for (const key of REFRESH_AFTER) void qc.invalidateQueries({ queryKey: [key, tenantId] })
  }
  const status = useQuery({
    queryKey: ['reload', tenantId, c.id],
    queryFn: () => api.reloadStatus(tenantId, c.id),
    // Follow a reload until the worker finishes it, also after leaving the page.
    refetchInterval: (q) => (running(q.state.data) ? 2_000 : false),
  })
  const reload = useMutation({
    mutationFn: () => api.reloadBills(tenantId, c.id, period || null),
    onSuccess: (s) => {
      qc.setQueryData(['reload', tenantId, c.id], s)
      // Inline jobs (local, tests) answer with the result straight away.
      if (!running(s)) refreshCosts()
    },
  })
  const s = status.data
  const busy = running(s)
  // When a reload finishes, show the new figures everywhere.
  const wasBusy = useRef(busy)
  useEffect(() => {
    if (wasBusy.current && !busy) {
      for (const key of REFRESH_AFTER) void qc.invalidateQueries({ queryKey: [key, tenantId] })
    }
    wasBusy.current = busy
  }, [busy, qc, tenantId])
  const waitUntil = s?.nextAllowedAt && !busy ? s.nextAllowedAt : null
  const source = billSource(c)

  return (
    <div className="mt-4 flex flex-col gap-3 rounded-sm bg-surface-2 p-3 text-sm">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="font-medium">Bills</p>
          <p className="text-secondary">
            Cloudoptics loads new bills from {source.from} every 6 hours. Reload them to read months again.
          </p>
        </div>
        {!open && (
          <Button ref={trigger} variant="secondary" onClick={() => setOpen(true)}>
            Reload bills…
          </Button>
        )}
      </div>
      {open && (
        <div ref={panel} className="flex flex-col gap-3 border-t border-border pt-3">
          <p className="text-secondary">
            Reloading {source.reread}, and replaces what Cloudoptics holds for those months. Use it when a month looks
            incomplete or out of date, or after Cloudoptics starts reading more from the bills (such as per-resource
            costs). Recommendations, budgets and anomalies are checked again afterwards. One reload an hour.
          </p>
          {source.missing && <p className="text-secondary">{source.missing}</p>}
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1">
              <span className="text-xs text-muted">Months</span>
              <select
                className="h-9 rounded-sm border border-border-strong bg-surface-1 px-2 text-sm"
                value={period}
                onChange={(e) => setPeriod(e.target.value)}
                disabled={busy || reload.isPending}
              >
                <option value="">All months in the export</option>
                {recentMonths().map((m) => (
                  <option key={m} value={m}>
                    {monthName(m)}
                  </option>
                ))}
              </select>
            </label>
            <Button disabled={busy || reload.isPending || waitUntil !== null} onClick={() => reload.mutate()}>
              {busy || reload.isPending ? 'Reloading…' : 'Reload'}
            </Button>
            <Button variant="ghost" onClick={() => setOpen(false)}>
              Close
            </Button>
          </div>
          {waitUntil && <p className="text-xs text-muted">You can reload again after {timeOf(waitUntil)}.</p>}
        </div>
      )}
      {reload.error && (
        // Another reload already waits in the queue: nothing the admin did wrong.
        <Alert tone={reload.error instanceof ApiError && reload.error.code === 'reload_queued' ? 'info' : 'error'}>
          {reload.error.message}
        </Alert>
      )}
      {s && s.status !== 'none' && <ReloadResult status={s} aws={providerOf(c.provider) === 'aws'} />}
    </div>
  )
}

/** An automatic reload: the months read before Cloudoptics changed how it reads bills. */
const AUTOMATIC = 'the months Cloudoptics read before it changed how it reads bills'

/** "August 2026", "August 2026 and September 2026", "July 2026, August 2026 and September 2026". */
function monthList(months: string[]): string {
  const names = months.map(monthName)
  const last = names.pop() ?? ''
  return names.length > 0 ? `${names.join(', ')} and ${last}` : last
}

/** An automatic reload that read no month because the months left wait for their next try (held). */
const heldBack = (s: ReloadStatus) =>
  s.reason === 'mapping_change' && s.status === 'succeeded' && s.periods.length === 0 && s.held.length > 0

/** Which months wait and when Cloudoptics tries them again, or that it stopped; and whether the admin must act. */
function heldNote(s: ReloadStatus): string {
  const months = monthList(s.held)
  const one = s.held.length === 1
  if (s.triesLeft === 0) {
    return `Cloudoptics has stopped trying ${months} on its own. Check that Cloudoptics can read the export bucket, then use Reload bills for ${one ? 'that month' : 'those months'}.`
  }
  const upTo = s.triesLeft ? `, up to ${s.triesLeft} more ${s.triesLeft === 1 ? 'time' : 'times'}` : ''
  return `${months} ${one ? 'waits for its' : 'wait for their'} next try. Cloudoptics tries ${one ? 'it' : 'them'} again a day after the last try${upTo}. There is nothing for you to do yet.`
}

/** What an automatic reload's result asks of the admin: nothing, or (after its last try) Reload bills. */
function automaticNote(s: ReloadStatus): string | null {
  if (s.reason !== 'mapping_change') return null
  if (s.status === 'succeeded') {
    if (s.periods.length > 0) return 'Cloudoptics did this on its own. There is nothing for you to do.'
    // Read no month: say so only when nothing waits for a next try (review #240 N9).
    return heldBack(s) ? heldNote(s) : 'Nothing was left to reload: newer bills had already replaced those months.'
  }
  if (s.triesLeft === null) return null
  if (s.triesLeft > 0) {
    return `Cloudoptics tries the months that failed again a day later, up to ${s.triesLeft} more ${s.triesLeft === 1 ? 'time' : 'times'}. There is nothing for you to do yet.`
  }
  return 'Cloudoptics has stopped trying on its own. Check that Cloudoptics can read the export bucket, then use Reload bills for these months.'
}

function ReloadResult({ status: s, aws }: { status: ReloadStatus; aws: boolean }) {
  const automatic = s.reason === 'mapping_change'
  const what = s.period ? monthName(s.period) : automatic ? AUTOMATIC : 'all months in the export'
  const note = automaticNote(s)
  if (running(s)) {
    return (
      <p role="status" className="text-secondary">
        Reloading {what}
        {s.requestedAt && `, started ${timeOf(s.requestedAt)}`}… This usually takes a few minutes.
      </p>
    )
  }
  const waits = heldBack(s)
  const tone = waits
    ? s.triesLeft === 0
      ? 'warning'
      : 'info'
    : s.status === 'succeeded'
      ? 'info'
      : s.status === 'partial'
        ? 'warning'
        : 'error'
  const title = waits
    ? s.triesLeft === 0
      ? 'No bills reloaded'
      : 'No bills reloaded yet'
    : s.status === 'succeeded'
      ? 'Bills reloaded'
      : s.status === 'partial'
        ? 'Bills partly reloaded'
        : 'The reload did not finish'
  return (
    <Alert tone={tone}>
      <p className="font-medium">
        {title}: {what}
        {s.finishedAt && `, ${new Date(s.finishedAt).toLocaleString()}`}.
      </p>
      {note && <p>{note}</p>}
      {s.error && <p>{s.error}</p>}
      {s.periods.length > 0 && (
        <ul className="mt-1 flex flex-col gap-0.5">
          {s.periods.map((p) => (
            <li key={p.period}>
              {monthName(p.period)}: {OUTCOME[p.outcome]}
              {p.detail && ` (${p.detail})`}
            </li>
          ))}
        </ul>
      )}
      {aws && s.periods.some((p) => p.outcome === 'not_in_bucket') && (
        <p className="mt-1">Months not in the bucket need AWS to backfill the export (a support case).</p>
      )}
    </Alert>
  )
}
