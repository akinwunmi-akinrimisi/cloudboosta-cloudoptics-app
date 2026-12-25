import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { ArrowLeft } from 'lucide-react'
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'

import { amountText, minorText, rangeTable, type ReviewDetail, type ReviewStatus } from '../../api/deploy'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, Card } from '../../components/ui'
import { CONFIDENCE_TEXT, MOVE_STATUS, effortText, savingText, shortDay } from '../applications/words'
import { DETAIL } from '../applications/screenWords'
import { REVIEW_STATUS, STAFF } from './words'
import { StaffLayout, staffProblem } from './StaffLayout'

// Plan Task 35 (S47): Cloudboosta's review of re-platform options before a customer sees them.
// The queue lists pending reviews first; a review shows the option's figures, the workload's
// profile, the model check, the evidence-pack figures the wording may use and the wording itself.
// Approve, or reject with a note. Every view is recorded in the workspace's audit log by the API.

export const REVIEW_STATUSES: ReviewStatus[] = ['pending', 'approved', 'rejected', 'superseded']
const reviewsKey = (status: ReviewStatus) => ['staff-reviews', status] as const
const reviewKey = (id: string) => ['staff-review', id] as const

export function DeployReviews({ status }: { status: ReviewStatus }) {
  const api = useApi()
  const navigate = useNavigate()
  const list = useQuery({ queryKey: reviewsKey(status), queryFn: () => api.listDeployReviews(status), retry: false })
  const filterId = useId()
  return (
    <StaffLayout title={STAFF.reviewsTitle}>
      <p className="text-sm text-secondary">{STAFF.reviewsIntro}</p>
      <div className="flex flex-col gap-1 text-sm">
        <label htmlFor={filterId} className="font-medium">
          {STAFF.statusFilter}
        </label>
        <select
          id={filterId}
          className="h-9 w-fit rounded-sm border border-border-strong bg-surface-1 px-2"
          value={status}
          onChange={(e) => void navigate({ to: '/staff/reviews', search: { status: e.target.value as ReviewStatus } })}
        >
          {REVIEW_STATUSES.map((s) => (
            <option key={s} value={s}>
              {REVIEW_STATUS[s]}
            </option>
          ))}
        </select>
      </div>
      {list.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {list.error && <Alert tone="error">{staffProblem(list.error)}</Alert>}
      {list.data && (
        <Card>
          {list.data.length === 0 ? (
            <p className="text-sm text-secondary">{STAFF.noReviews}</p>
          ) : (
            <div className="overflow-x-auto" role="region" aria-label={STAFF.reviewsTitle} tabIndex={0}>
              <table aria-label={STAFF.reviewsTitle} className="w-full text-left text-sm">
                <thead className="text-secondary">
                  <tr>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colOption}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colWorkspace}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colApplication}
                    </th>
                    <th scope="col" className="py-2 pr-3 font-medium">
                      {STAFF.colPart}
                    </th>
                    <th scope="col" className="py-2 font-medium">
                      {STAFF.colAsked}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {list.data.map((r) => (
                    <tr key={r.reviewId} className="border-t border-border align-top">
                      <th scope="row" className="py-2 pr-3 font-normal break-words">
                        <Link
                          to="/staff/reviews/$reviewId"
                          params={{ reviewId: r.reviewId }}
                          aria-label={STAFF.openReview(r.optionTitle, r.applicationName)}
                          className="font-medium text-link underline"
                        >
                          {r.optionTitle}
                        </Link>
                      </th>
                      <td className="py-2 pr-3 break-words">{r.workspaceName}</td>
                      <td className="py-2 pr-3 break-words">{r.applicationName}</td>
                      <td className="py-2 pr-3 break-words">{r.workloadLabel}</td>
                      <td className="py-2">{shortDay(r.createdAt)}</td>
                    </tr>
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

export function DeployReviewDetail({ reviewId }: { reviewId: string }) {
  const api = useApi()
  const review = useQuery({ queryKey: reviewKey(reviewId), queryFn: () => api.getDeployReview(reviewId), retry: false })
  const r = review.data
  return (
    <StaffLayout title={r ? STAFF.reviewTitle(r.optionTitle, r.applicationName) : STAFF.reviewsTitle}>
      <Link to="/staff/reviews" className="inline-flex items-center gap-1 text-sm text-link underline">
        <ArrowLeft size={16} aria-hidden="true" /> {STAFF.backToReviews}
      </Link>
      {review.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {review.error && <Alert tone="error">{staffProblem(review.error)}</Alert>}
      {r && <Review r={r} />}
    </StaffLayout>
  )
}

function Block({ title, children }: { title: string; children: ReactNode }) {
  const id = useId()
  return (
    <Card>
      <section aria-labelledby={id} className="flex min-w-0 flex-col gap-2 text-sm">
        <h2 id={id} className="font-medium">
          {title}
        </h2>
        {children}
      </section>
    </Card>
  )
}

function Review({ r }: { r: ReviewDetail }) {
  const o = r.option
  // Staff read USD; the API rounded each figure once (`shown`), so nothing is rounded here.
  const saving = o?.saving ? savingText(rangeTable([o.saving], null, 'USD').rows[0]!) : null
  const oneOff = o?.oneOff ? rangeTable([o.oneOff], null, 'USD').rows[0]! : null
  const status = o ? (MOVE_STATUS as Record<string, string>)[o.status] ?? o.status : null
  const confidence = o?.confidence ? (CONFIDENCE_TEXT as Record<string, string>)[o.confidence] ?? o.confidence : null
  const wording = Object.entries(r.narrative)
  return (
    <>
      <p className="text-sm text-secondary">
        {[r.workspaceName, r.workloadLabel, shortDay(r.createdAt), REVIEW_STATUS[r.status as ReviewStatus] ?? r.status].join(' · ')}
      </p>
      <Block title={STAFF.optionTitle}>
        <p>
          <span className="font-medium">{r.optionTitle}</span>
          {r.variant && ` · ${r.variant}`}
          {status && ` · ${status}`}
        </p>
        {o ? (
          <>
            {o.listMonthUsd !== null && <p>{DETAIL.listCost(amountText(o.listMonthShown, 'USD'))}</p>}
            {o.effectiveMonthUsd !== null && <p>{DETAIL.effectiveCost(amountText(o.effectiveMonthShown, 'USD'))}</p>}
            {saving && <p className="break-words">{saving}</p>}
            {oneOff && <p className="break-words">{DETAIL.oneOff(DETAIL.oneOffRange(minorText(oneOff, 'p50'), minorText(oneOff, 'p10'), minorText(oneOff, 'p90')))}</p>}
            {o.effortDays && <p>{effortText(o.effortDays.map(Number) as [number, number, number])}</p>}
            {confidence && <p>{confidence}</p>}
          </>
        ) : (
          <p className="text-secondary">{STAFF.noOption}</p>
        )}
      </Block>
      <Block title={STAFF.profileTitle}>
        {r.profile && Object.keys(r.profile).length > 0 ? (
          <table aria-label={STAFF.profileTitle} className="w-full text-left">
            <tbody>
              {Object.entries(r.profile).map(([k, v]) => (
                <tr key={k} className="border-t border-border first:border-t-0">
                  <th scope="row" className="py-1 pr-3 font-mono text-xs font-normal break-all">
                    {k}
                  </th>
                  <td className="py-1 break-words">{shown(v)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="text-secondary">{STAFF.noProfile}</p>
        )}
      </Block>
      <Block title={STAFF.gateTitle}>
        <p className="break-words">{r.gate.message}</p>
      </Block>
      <Block title={STAFF.beforeTitle}>
        <ul className="list-disc pl-5">
          {(o?.beforeYouMove ?? []).map((b) => (
            <li key={b} className="break-words">
              {b}
            </li>
          ))}
        </ul>
      </Block>
      <Block title={STAFF.factsTitle}>
        <div className="overflow-x-auto" role="region" aria-label={STAFF.figures(STAFF.factsTitle)} tabIndex={0}>
          <table aria-label={STAFF.factsTitle} className="w-full text-left">
            <thead className="text-secondary">
              <tr>
                <th scope="col" className="py-1 pr-3 font-medium">
                  {STAFF.colFact}
                </th>
                <th scope="col" className="py-1 font-medium">
                  {STAFF.colValue}
                </th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(r.facts).map(([id, v]) => (
                <tr key={id} className="border-t border-border">
                  <th scope="row" className="py-1 pr-3 font-mono text-xs font-normal break-all">
                    {id}
                  </th>
                  <td className="py-1 break-words">{shown(v)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Block>
      <Block title={STAFF.narrativeTitle}>
        {wording.length === 0 ? (
          <p className="text-secondary">{STAFF.noNarrative}</p>
        ) : (
          wording.map(([id, text]) => (
            <div key={id} className="flex min-w-0 flex-col gap-0.5">
              <p className="font-mono text-xs text-secondary break-all">{id}</p>
              <p className="break-words whitespace-pre-line">{text}</p>
            </div>
          ))
        )}
      </Block>
      <Decide r={r} />
    </>
  )
}

/** A fact or profile value as text: strings as they are, a curve or a crossing as its values. */
function shown(v: unknown): string {
  return typeof v === 'string' ? v : typeof v === 'number' ? String(v) : JSON.stringify(v)
}

function Decide({ r }: { r: ReviewDetail }) {
  const api = useApi()
  const qc = useQueryClient()
  const noteId = useId()
  const hintId = useId()
  const errorId = useId()
  const [note, setNote] = useState('')
  const [missing, setMissing] = useState(false)
  const [done, setDone] = useState<'approved' | 'rejected' | null>(null)
  const noteRef = useRef<HTMLTextAreaElement>(null)
  const resultRef = useRef<HTMLParagraphElement>(null)
  const decide = useMutation({
    mutationFn: (decision: 'approved' | 'rejected') => api.decideDeployReview(r.reviewId, { decision, note: note.trim() || null }),
    onSuccess: (made) => {
      setDone(made.status)
      void qc.invalidateQueries({ queryKey: reviewKey(r.reviewId) })
      void qc.invalidateQueries({ queryKey: ['staff-reviews'] })
    },
    onError: (error) => {
      // 409: decided by someone else, or the latest report moved on (PR #192): read it again.
      if (error instanceof ApiError && error.status === 409) {
        void qc.invalidateQueries({ queryKey: reviewKey(r.reviewId) })
        void qc.invalidateQueries({ queryKey: ['staff-reviews'] })
      }
    },
  })
  const conflict = decide.error instanceof ApiError && decide.error.status === 409
  // The buttons go once a decision is recorded: focus moves to the line that says so (WCAG 2.4.3).
  useEffect(() => {
    if (done !== null) resultRef.current?.focus()
  }, [done])
  const reject = () => {
    if (note.trim() === '') {
      setMissing(true)
      noteRef.current?.focus()
      return
    }
    decide.mutate('rejected')
  }
  const open = r.status === 'pending' && r.current && done === null && !conflict
  return (
    <Card>
      <div className="flex flex-col gap-3 text-sm">
        <p ref={resultRef} tabIndex={-1} aria-live="polite" className="font-medium">
          {done === 'approved' ? STAFF.approved : done === 'rejected' ? STAFF.rejected : ''}
        </p>
        {r.decidedAt && (
          <div>
            <p>{STAFF.decided(REVIEW_STATUS[r.status as ReviewStatus] ?? r.status, r.decidedByEmail, shortDay(r.decidedAt))}</p>
            {r.note && <p className="break-words text-secondary">{r.note}</p>}
          </div>
        )}
        {r.status === 'pending' && !r.current && <Alert tone="info">{STAFF.stale}</Alert>}
        {open && (
          <>
            <div className="flex flex-col gap-1">
              <label htmlFor={noteId} className="font-medium">
                {STAFF.note}
              </label>
              <textarea
                ref={noteRef}
                id={noteId}
                className="min-h-20 rounded-sm border border-border-strong bg-surface-1 px-3 py-2"
                value={note}
                maxLength={2000}
                aria-invalid={missing ? true : undefined}
                aria-describedby={missing ? `${hintId} ${errorId}` : hintId}
                onChange={(e) => {
                  setNote(e.target.value)
                  if (e.target.value.trim() !== '') setMissing(false)
                }}
              />
              <p id={hintId} className="text-xs text-secondary">
                {STAFF.noteHint}
              </p>
              {missing && (
                <p id={errorId} role="alert" className="text-xs text-critical-ink">
                  {STAFF.noteRequired}
                </p>
              )}
            </div>
            <div className="flex flex-wrap gap-2">
              <Button disabled={decide.isPending} onClick={() => decide.mutate('approved')}>
                {STAFF.approve}
              </Button>
              <Button variant="secondary" disabled={decide.isPending} onClick={reject}>
                {STAFF.reject}
              </Button>
            </div>
          </>
        )}
        {conflict && (
          <Alert tone="error">
            <p>{staffProblem(decide.error)}</p>
            <p>{STAFF.conflict}</p>
          </Alert>
        )}
        {decide.error && !conflict && <Alert tone="error">{staffProblem(decide.error)}</Alert>}
      </div>
    </Card>
  )
}
