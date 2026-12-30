import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, Navigate } from '@tanstack/react-router'
import { useEffect, useState } from 'react'

import { useApi } from '../app/context'
import { ApiError, type ReviewAction, type ReviewMark } from '../api/types'
import { Alert, Button, Card, Logo } from '../components/ui'
import { useWorkspace } from './Workspace'

// PRD v2 REV (ADR-038): the founder weekly review, the same page as Monday's email. Every sentence,
// figure and term comes from the API in the reader's currency; this page lays them out. Done and
// Not relevant here are the email's links' change; an owner is chosen with the recommendation's own
// assignment.

const failed = (e: unknown, fallback: string) => (e instanceof ApiError ? e.message : fallback)

function Action({ a, tenantId, canAct }: { a: ReviewAction; tenantId: string; canAct: boolean }) {
  const api = useApi()
  const qc = useQueryClient()
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ['weekly-review', tenantId] })
    void qc.invalidateQueries({ queryKey: ['recommendations', tenantId] })
    void qc.invalidateQueries({ queryKey: ['recommendation-summary', tenantId] })
  }
  const mark = useMutation({
    mutationFn: (m: ReviewMark) => api.markReviewAction(tenantId, a.id, m),
    onSuccess: refresh,
  })
  const owner = useMutation({
    mutationFn: (assigneeId: string | null) => api.updateRecommendation(tenantId, a.id, { assigneeId }),
    onSuccess: refresh,
  })
  const members = useQuery({
    queryKey: ['members', tenantId],
    queryFn: () => api.listMembers(tenantId),
    enabled: canAct && a.state === 'open',
  })
  const titleId = `review-${a.id}`
  const open = a.state === 'open'
  return (
    <li className="flex flex-col gap-2 border-t border-border pt-4">
      <h3 id={titleId} className="font-semibold">
        {a.title}
      </h3>
      {a.stateText && <p className="text-sm font-medium">{a.stateText}</p>}
      {open && (
        <>
          <p className="text-sm">{a.saving}</p>
          <p className="text-sm">{a.risk}</p>
          {canAct ? (
            <label className="flex flex-wrap items-center gap-2 text-sm">
              <span>Owner</span>
              <select
                className="h-8 max-w-full rounded-sm border border-border-strong bg-surface-1 px-2 text-sm"
                value={a.assigneeId ?? ''}
                disabled={owner.isPending}
                aria-describedby={titleId}
                onChange={(e) => owner.mutate(e.target.value || null)}
              >
                <option value="">No one yet</option>
                {(members.data ?? [])
                  .filter((m) => m.role !== 'viewer')
                  .map((m) => (
                    <option key={m.userId} value={m.userId}>
                      {m.displayName || m.email}
                    </option>
                  ))}
              </select>
            </label>
          ) : (
            <p className="text-sm">{a.owner}</p>
          )}
          <ol className="list-decimal pl-5 text-sm">
            {a.steps.map((step, i) => (
              <li key={i}>{step}</li>
            ))}
          </ol>
          {canAct && (
            <div className="flex flex-wrap gap-2">
              <Button aria-describedby={titleId} disabled={mark.isPending} onClick={() => mark.mutate('done')}>
                Mark as done
              </Button>
              <Button
                variant="secondary"
                aria-describedby={titleId}
                disabled={mark.isPending}
                onClick={() => mark.mutate('not_relevant')}
              >
                Not relevant
              </Button>
            </div>
          )}
        </>
      )}
      <p className="flex flex-wrap gap-4 text-sm">
        <Link to="/recommendations/$recommendationId" params={{ recommendationId: a.id }} className="underline">
          Open it in Cloudoptics
        </Link>
        {open && a.consoleUrl && (
          <a href={a.consoleUrl} target="_blank" rel="noreferrer" className="underline">
            Open it in the console
          </a>
        )}
      </p>
      {(mark.error || owner.error) && (
        <Alert tone="error">{failed(mark.error ?? owner.error, 'Could not save. Try again.')}</Alert>
      )}
    </li>
  )
}

/** The latest week's review (the app's `/review`), shown only when the deployment has it on. */
export function WeeklyReview() {
  const api = useApi()
  const { tenantId, tenant } = useWorkspace()
  const on = tenant.data?.weeklyReview === true
  const review = useQuery({
    queryKey: ['weekly-review', tenantId],
    queryFn: () => api.weeklyReview(tenantId as string),
    enabled: tenantId !== null && on,
    retry: false,
  })
  if (tenantId === null || tenant.isPending) return null
  if (!on) return <Navigate to="/overview" />
  if (review.isPending) return <p className="text-sm text-secondary">Loading the weekly review…</p>
  if (review.error) {
    const none = review.error instanceof ApiError && review.error.status === 404
    return (
      <Alert tone={none ? 'info' : 'error'}>
        {none ? 'No weekly review yet: there are no bills for last week.' : failed(review.error, 'Could not load the review.')}
      </Alert>
    )
  }
  const r = review.data
  return (
    <div className="flex max-w-3xl flex-col gap-6">
      <div>
        <h1 className="text-2xl font-semibold">{r.heading}</h1>
        <p className="text-sm text-secondary">{r.intro}</p>
      </div>
      {r.sections.map((s) => (
        <Card key={s.title} className="flex flex-col gap-2">
          <h2 className="text-lg font-semibold">{s.title}</h2>
          <ul className="list-disc pl-5 text-sm">
            {s.lines.map((line, i) => (
              <li key={i}>{line}</li>
            ))}
          </ul>
          <Link to={s.path} className="text-sm underline">
            {s.link}
          </Link>
        </Card>
      ))}
      <Card>
        <h2 className="text-lg font-semibold">{r.actionsTitle}</h2>
        {r.actions.length === 0 ? (
          <p className="text-sm">{r.actionsEmpty}</p>
        ) : (
          <ol className="mt-2 flex flex-col gap-4">
            {r.actions.map((a) => (
              <Action key={a.id} a={a} tenantId={tenantId} canAct={r.canAct} />
            ))}
          </ol>
        )}
      </Card>
      {r.words.length > 0 && (
        <Card>
          <h2 className="text-lg font-semibold">{r.wordsTitle}</h2>
          <dl className="mt-2 flex flex-col gap-2 text-sm">
            {r.words.map((w) => (
              <div key={w.term}>
                <dt className="inline font-medium">{w.term}: </dt>
                <dd className="inline">{w.meaning}</dd>
              </div>
            ))}
          </dl>
        </Card>
      )}
      <p className="text-xs text-secondary">{r.footer}</p>
    </div>
  )
}

/**
 * The page a "Mark as done" or "Not relevant" link in the email opens (ADR-038 §5), with no sign-in.
 * The secret is the address's fragment, which no request carries; the page takes it out of the
 * address at once, asks, and sends it in a POST only when the button is pressed. Opening the page
 * (a mail scanner opening the link) changes nothing.
 */
export function ReviewLink() {
  const api = useApi()
  const [token] = useState(() => window.location.hash.slice(1))
  useEffect(() => {
    if (window.location.hash) window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search)
  }, [])
  const check = useQuery({ queryKey: ['review-link'], queryFn: () => api.checkReviewLink(token), retry: false, gcTime: 0 })
  const use = useMutation({ mutationFn: () => api.applyReviewLink(token) })
  const page = use.data ?? check.data
  return (
    <main id="main" className="mx-auto flex max-w-lg flex-col gap-4 px-4 py-10">
      <p className="flex items-center gap-2 font-semibold">
        <Logo size={26} /> Cloudoptics
      </p>
      {page ? (
        <>
          <h1 className="text-2xl font-semibold">{page.heading}</h1>
          <p role="status">{page.message}</p>
          {page.button && !use.data && (
            <div>
              <Button disabled={use.isPending} onClick={() => use.mutate()}>
                {page.button}
              </Button>
            </div>
          )}
        </>
      ) : check.isPending ? (
        <p role="status">Checking the link…</p>
      ) : (
        <Alert tone="error">{failed(check.error, 'This link could not be checked. Try again in a minute.')}</Alert>
      )}
      {use.error && <Alert tone="error">{failed(use.error, 'Could not save. Try again.')}</Alert>}
      <Link to="/review" className="text-sm underline">
        Open your weekly review in Cloudoptics
      </Link>
    </main>
  )
}
