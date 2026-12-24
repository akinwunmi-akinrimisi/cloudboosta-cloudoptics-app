import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import type { StaffBuildRequest } from '../../api/deploy'
import { useApi } from '../../app/context'
import { Alert, Button, Card, cx } from '../../components/ui'
import { shortDay } from '../applications/words'
import { BUILD_STATUS, STAFF } from './words'
import { StaffLayout, staffProblem } from './StaffLayout'

// Plan Task 35 (Task 28): customers' requests for Cloudboosta to build an option or a move. The
// email Cloudboosta gets is two lines, the id and a link here (S48); the link marks its request.
// "Changed" means the recommendation changed after the customer asked.

const KEY = ['staff-build-requests'] as const

export function BuildRequests({ requestId }: { requestId?: string }) {
  const api = useApi()
  const list = useQuery({ queryKey: KEY, queryFn: () => api.listStaffBuildRequests(), retry: false })
  return (
    <StaffLayout title={STAFF.buildsTitle}>
      <p className="text-sm text-secondary">{STAFF.buildsIntro}</p>
      {list.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {list.error && <Alert tone="error">{staffProblem(list.error)}</Alert>}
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
                    <Row key={b.id} b={b} current={b.id === requestId} />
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

function Row({ b, current }: { b: StaffBuildRequest; current: boolean }) {
  const api = useApi()
  const qc = useQueryClient()
  const [next, setNext] = useState<'contacted' | 'closed'>(b.status === 'open' ? 'contacted' : 'closed')
  const [saved, setSaved] = useState<'contacted' | 'closed' | null>(null)
  const savedRef = useRef<HTMLParagraphElement>(null)
  const set = useMutation({
    mutationFn: () => api.setBuildRequestStatus(b.id, next),
    onSuccess: () => {
      setSaved(next)
      void qc.invalidateQueries({ queryKey: KEY })
    },
  })
  // A closed request loses its control: focus moves to the line that says it was saved (WCAG 2.4.3).
  useEffect(() => {
    if (saved !== null) savedRef.current?.focus()
  }, [saved])
  const item = b.itemTitle ?? b.itemId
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
      <td className="py-2 pr-3">{shortDay(b.requestedAt)}</td>
      <td className="py-2 pr-3">{BUILD_STATUS[b.status]}</td>
      <td className="py-2">
        {b.status !== 'closed' && (
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label={STAFF.setStatus(item, b.workspaceName)}
              className="h-9 rounded-sm border border-border-strong bg-surface-1 px-2"
              value={next}
              onChange={(e) => setNext(e.target.value as 'contacted' | 'closed')}
            >
              {(['contacted', 'closed'] as const).map((s) => (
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
