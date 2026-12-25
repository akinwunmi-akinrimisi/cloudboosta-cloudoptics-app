import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'

import type { StaffBuildRequest } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, Card, cx } from '../../components/ui'
import { dayAndTime, instant } from '../../lib/time'
import { BUILD_STATUS, STAFF, emailLinkProblem } from './words'
import { StaffLayout, staffProblem } from './StaffLayout'

// Plan Task 35 (Task 28): customers' requests for Cloudboosta to build an option or a move. The
// email Cloudboosta gets is two lines, the id and a link here (S48); the link marks its request.
// "Changed" means the recommendation changed after the customer asked. The list is #199's working
// list (open and contacted): a request closed here leaves it, so focus goes to the page heading
// and a status line says so (WCAG 2.4.3, 4.1.3). The email's request may have been closed since
// (3d-10c): when it is not in the list, the page reads it by id and shows it, or says it is gone,
// the same way. Each row and the email's request say when it was asked for, when staff contacted
// it and closed it, and who closed it (0096, 3d-10d), all in the reader's own time zone.

const KEY = ['staff-build-requests'] as const

/** The status changes the API allows (review_routes BUILD_MOVES): a closed request stays closed,
 *  and a contacted one can only be closed. Anything else is its 409. */
const NEXT: Record<StaffBuildRequest['status'], ('contacted' | 'closed')[]> = {
  open: ['contacted', 'closed'],
  contacted: ['closed'],
  closed: [],
}

export function BuildRequests({ requestId }: { requestId?: string }) {
  const api = useApi()
  const list = useQuery({ queryKey: KEY, queryFn: () => api.listStaffBuildRequests(), retry: false })
  // Under KEY, so a status change here reads it again too.
  const notListed = requestId !== undefined && list.data !== undefined && !list.data.some((b) => b.id === requestId)
  const linked = useQuery({
    queryKey: [...KEY, requestId],
    queryFn: () => api.getStaffBuildRequest(requestId!),
    enabled: notListed,
    retry: false,
  })
  const shown = notListed ? linked.data : undefined
  const linkLine = !notListed
    ? null
    : shown
      ? STAFF.emailNotListed(shown.itemTitle, shown.workspaceName, BUILD_STATUS[shown.status])
      : linked.error
        ? emailLinkProblem(linked.error)
        : null
  const heading = useRef<HTMLHeadingElement>(null)
  const [closed, setClosed] = useState<{ line: string } | null>(null)
  useEffect(() => {
    if (closed || linkLine) heading.current?.focus()
  }, [closed, linkLine])
  return (
    <StaffLayout title={STAFF.buildsTitle} headingRef={heading}>
      <p className="text-sm text-secondary">{STAFF.buildsIntro}</p>
      <p role="status" className="text-sm font-medium empty:sr-only">
        {closed?.line ?? linkLine}
      </p>
      {list.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {list.error && <Alert tone="error">{staffProblem(list.error)}</Alert>}
      {notListed && linked.error && linkLine === null && <Alert tone="error">{staffProblem(linked.error)}</Alert>}
      {shown && <FromEmail b={shown} />}
      {list.data && (
        <Card>
          {list.data.length === 0 ? (
            <p className="text-sm text-secondary">{STAFF.noBuilds}</p>
          ) : (
            <div className="overflow-x-auto" role="region" aria-label={STAFF.buildsTitle} tabIndex={0}>
              <table aria-label={STAFF.buildsTitle} className="w-full min-w-[48rem] text-left text-sm">
                <thead className="text-secondary">
                  <tr>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colItem}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colWorkspace}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colApplication}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colAsked}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colStatus}
                    </th>
                    <th scope="col" className="py-2 font-medium">
                      {STAFF.colChange}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {list.data.map((b) => (
                    <Row key={b.id} b={b} current={b.id === requestId} onClosed={(line) => setClosed({ line })} />
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}
    </StaffLayout>
  )
}

/** A time as the reader's clock shows it, and for software as a valid HTML `datetime` (UTC, to the
 *  millisecond: the API sends microseconds). */
const When = ({ iso }: { iso: string }) => <time dateTime={instant(iso).toISOString()}>{dayAndTime(iso)}</time>

/**
 * When staff contacted it and closed it, and who closed it (0096), as term and value, in that
 * order. The status tells a null time apart: contacted with no contact time, or closed with no
 * close time (so no closer either), was recorded before 0096 and is "not recorded". Any other null
 * is left out: on an open request it is "not yet", and a closed request with no contact time may
 * have been closed straight from open, so no words would be true of every case.
 */
function times(b: StaffBuildRequest): [string, ReactNode][] {
  const out: [string, ReactNode][] = []
  if (b.contactedAt) out.push([STAFF.contactedOn, <When key="contacted" iso={b.contactedAt} />])
  else if (b.status === 'contacted') out.push([STAFF.contactedOn, STAFF.notRecorded])
  if (b.closedAt) out.push([STAFF.closedOn, <When key="closed" iso={b.closedAt} />])
  else if (b.status === 'closed') out.push([STAFF.closedOn, STAFF.notRecorded])
  if (b.closedByEmail) out.push([STAFF.closedBy, b.closedByEmail])
  return out
}

/** The email's request, read by id because it is not in the working list (closed since). */
function FromEmail({ b }: { b: StaffBuildRequest }) {
  const id = useId()
  const facts: [string, ReactNode][] = [
    [STAFF.colWorkspace, b.workspaceName],
    [STAFF.colApplication, `${b.applicationName} · ${b.workloadLabel}`],
    [STAFF.colAsked, <When key="asked" iso={b.requestedAt} />],
    [STAFF.colStatus, BUILD_STATUS[b.status]],
    ...times(b),
  ]
  return (
    <Card>
      <section aria-labelledby={id} className="flex min-w-0 flex-col gap-2 text-sm">
        <h2 id={id} className="font-medium">
          {STAFF.fromEmail}
        </h2>
        <p className="break-words">
          <span className="font-medium">{b.itemTitle}</span>
          <span className="block font-mono text-xs text-secondary">{b.id}</span>
        </p>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {facts.map(([term, value]) => (
            <div key={term} className="contents">
              <dt className="text-secondary">{term}</dt>
              <dd className="min-w-0 wrap-anywhere">{value}</dd>
            </div>
          ))}
        </dl>
        {b.changed && (
          <p className="flex flex-col gap-0.5">
            <span className="w-fit rounded-full bg-warning-soft px-2 py-0.5 text-xs font-medium text-warning-ink">{STAFF.changed}</span>
            <span className="text-xs text-secondary">{STAFF.changedNote}</span>
          </p>
        )}
      </section>
    </Card>
  )
}

/** Under a row's status: when it was contacted (and closed), as the card says it. */
function RowTimes({ b }: { b: StaffBuildRequest }) {
  const facts = times(b)
  if (facts.length === 0) return null
  return (
    <dl className="mt-1 text-xs text-secondary">
      {facts.map(([term, value]) => (
        <div key={term}>
          <dt className="inline after:content-[':']">{term}</dt> <dd className="inline">{value}</dd>
        </div>
      ))}
    </dl>
  )
}

function Row({ b, current, onClosed }: { b: StaffBuildRequest; current: boolean; onClosed: (line: string) => void }) {
  const api = useApi()
  const qc = useQueryClient()
  const choices = NEXT[b.status]
  const [picked, setNext] = useState<'contacted' | 'closed'>(b.status === 'open' ? 'contacted' : 'closed')
  // Read again after a 409, the row may allow less than was picked.
  const next = choices.includes(picked) ? picked : (choices[0] ?? picked)
  const [saved, setSaved] = useState<'contacted' | 'closed' | null>(null)
  const savedRef = useRef<HTMLParagraphElement>(null)
  const item = b.itemTitle
  const set = useMutation({
    mutationFn: () => api.setBuildRequestStatus(b.id, next),
    onSuccess: () => {
      if (next === 'closed') onClosed(STAFF.closedGone(item, b.workspaceName))
      else setSaved(next)
      void qc.invalidateQueries({ queryKey: KEY })
    },
    // 409: changed in the meantime (BUILD_MOVES). Read the list again, so the row shows its latest
    // state; one closed in the meantime leaves it, and the page's status line says why.
    onError: async (error) => {
      if (!(error instanceof ApiError && error.status === 409)) return
      await qc.invalidateQueries({ queryKey: KEY })
      const listed = qc.getQueryData<StaffBuildRequest[]>(KEY)?.some((x) => x.id === b.id)
      if (listed === false) onClosed(STAFF.closedMeanwhile(error.message, item, b.workspaceName))
    },
  })
  // Contacted: the row stays, and focus moves to the line that says it was saved (WCAG 2.4.3).
  useEffect(() => {
    if (saved !== null) savedRef.current?.focus()
  }, [saved])
  return (
    <tr aria-current={current ? 'true' : undefined} className={cx('border-t border-border align-top', current && 'bg-accent-soft')}>
      <th scope="row" className="py-2 pr-3 font-normal break-words">
        <span className="font-medium">{item}</span>
        <span className="block font-mono text-xs text-secondary">{b.id}</span>
        {current && <span className="mt-1 block text-xs font-medium">{STAFF.fromEmail}</span>}
        {b.changed && (
          <span className="mt-1 flex flex-col gap-0.5">
            <span className="w-fit rounded-full bg-warning-soft px-2 py-0.5 text-xs font-medium text-warning-ink">{STAFF.changed}</span>
            <span className="text-xs text-secondary">{STAFF.changedNote}</span>
          </span>
        )}
      </th>
      <td className="py-2 pr-3 break-words">{b.workspaceName}</td>
      <td className="py-2 pr-3 break-words">
        {b.applicationName}
        <span className="block text-xs text-secondary">{b.workloadLabel}</span>
      </td>
      <td className="py-2 pr-3">
        <When iso={b.requestedAt} />
      </td>
      <td className="py-2 pr-3">
        {BUILD_STATUS[b.status]}
        <RowTimes b={b} />
      </td>
      <td className="py-2">
        {choices.length > 0 && (
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label={STAFF.setStatus(item, b.workspaceName)}
              className="h-9 rounded-sm border border-border-strong bg-surface-1 px-2"
              value={next}
              onChange={(e) => setNext(e.target.value as 'contacted' | 'closed')}
            >
              {choices.map((s) => (
                <option key={s} value={s}>
                  {BUILD_STATUS[s]}
                </option>
              ))}
            </select>
            <Button variant="secondary" disabled={set.isPending} onClick={() => set.mutate()}>
              {STAFF.save}
            </Button>
          </div>
        )}
        <p ref={savedRef} tabIndex={-1} aria-live="polite" className="text-xs text-secondary">
          {saved ? STAFF.statusSaved(BUILD_STATUS[saved]) : ''}
        </p>
        {set.error && <Alert tone="error">{staffProblem(set.error)}</Alert>}
      </td>
    </tr>
  )
}
