import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ChevronDown, ChevronRight } from 'lucide-react'
import { useEffect, useState } from 'react'

import type { ConnectionGroups, GroupSummary, MapCosts } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, cx } from '../../components/ui'
import type { Shown } from '../../lib/money'
import { CostSummary, useCostMoney, useMapCosts } from './CostSummary'
import { useWorkspace } from '../Workspace'
import { groupProblem, plural } from './words'

// ADR-023 screen 2: the applications of one AWS connection, in the order a person works through
// them: what to review, what is confirmed, what is shared, what is in no application, and what
// was rejected. The server decides every action; roles only hide buttons here.

/** How often the list is read again while grouping runs, and for how long. */
export const POLL_MS = 10_000
export const POLL_FOR_MS = 120_000

export const applicationsKey = (tenantId: string) => ['map-applications', tenantId] as const

/** Every connection's groups, rejected ones included (the list folds them away). */
export function useApplications(tenantId: string) {
  const api = useApi()
  const [since] = useState(() => Date.now())
  return useQuery({
    queryKey: applicationsKey(tenantId),
    queryFn: () => api.listApplications(tenantId, { rejected: true }),
    refetchInterval: (q) =>
      q.state.data?.some((c) => c.build.state === 'pending') && Date.now() - since < POLL_FOR_MS ? POLL_MS : false,
  })
}

/** One group's cost for the period, as the list shows it. */
export interface RowCost {
  /** USD, for sorting only; the figures shown are the server's (`shown`, `sharedShown`). */
  usd: string
  sharedUsd: string
  shown: Shown
  sharedShown: Shown | null
  days: number
  show: (shown: Shown | null | undefined) => string
}

function Row({ group, cost, children }: { group: GroupSummary; cost?: RowCost; children?: React.ReactNode }) {
  return (
    <li className="flex flex-col gap-1 border-t border-border py-2 first:border-t-0 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0">
        <Link
          to="/applications/$groupId"
          params={{ groupId: group.id }}
          className="font-medium break-words text-link underline-offset-2 hover:underline"
        >
          {group.name}
        </Link>
        <span className="block text-secondary">
          {group.memberCount === 0 && group.status === 'confirmed'
            ? 'No resources found in the latest map'
            : plural(group.memberCount, 'resource', 'resources')}
        </span>
        {cost && (
          <span className="block">
            <span className="font-medium tabular-nums">{cost.show(cost.shown)}</span>
            <span className="text-secondary"> · last {cost.days.toLocaleString()} days</span>
            {Number(cost.sharedUsd) > 0 && cost.sharedShown && (
              <span className="text-secondary"> · includes {cost.show(cost.sharedShown)} shared</span>
            )}
          </span>
        )}
      </div>
      {children && <div className="flex flex-wrap items-center gap-2">{children}</div>}
    </li>
  )
}

/** The application drawn as an AWS diagram with its costs (stage 4). */
function DiagramLink({ group }: { group: GroupSummary }) {
  return (
    <Link to="/applications/$groupId/diagram" params={{ groupId: group.id }} className="text-link underline">
      Diagram<span className="sr-only"> of {group.name}</span>
    </Link>
  )
}

function Section({ title, count, children }: { title: string; count?: number; children: React.ReactNode }) {
  return (
    <section className="flex flex-col gap-1">
      <h3 className="flex items-center gap-2 font-medium">
        {title}
        {count !== undefined && (
          <span className="rounded-full bg-accent-soft px-2 py-0.5 text-xs text-primary">
            {count.toLocaleString()}
            <span className="sr-only"> to review</span>
          </span>
        )}
      </h3>
      {children}
    </section>
  )
}

/** Each group's cost from the costs entry, and the list sorted most expensive first. */
function costing(entry: MapCosts | undefined, show: RowCost['show']) {
  const by = new Map<string, RowCost>()
  if (entry?.period && entry.state !== 'no_bills') {
    const days = entry.period.days
    for (const a of entry.applications) {
      by.set(a.groupId, { usd: a.costUsd, sharedUsd: a.sharedInUsd, shown: a.costShown, sharedShown: a.sharedInShown, days, show })
    }
    for (const a of entry.shared) by.set(a.groupId, { usd: a.costUsd, sharedUsd: '0', shown: a.costShown, sharedShown: null, days, show })
  }
  const sort = (gs: GroupSummary[]) =>
    gs
      .map((g, i) => ({ g, i, c: by.has(g.id) ? Number(by.get(g.id)!.usd) : -Infinity }))
      .sort((a, b) => b.c - a.c || a.i - b.i)
      .map((x) => x.g)
  return { cost: (g: GroupSummary) => by.get(g.id), sort }
}

export function GroupList({
  tenantId,
  connectionId,
  canWrite,
  label = 'this AWS account',
}: {
  tenantId: string
  connectionId: string
  canWrite: boolean
  /** The connection's name, for the cost table's label. */
  label?: string
}) {
  const api = useApi()
  const qc = useQueryClient()
  const list = useApplications(tenantId)
  const costs = useMapCosts(tenantId)
  const { me } = useWorkspace()
  const costEntry = costs.data?.find((c) => c.connectionId === connectionId)
  const { show } = useCostMoney()
  const { cost, sort } = costing(costEntry, show)
  const [error, setError] = useState<{ text: string; reload: boolean } | null>(null)
  const [showRejected, setShowRejected] = useState(false)
  const reloadList = () => void qc.invalidateQueries({ queryKey: applicationsKey(tenantId) })
  const restore = useMutation({
    mutationFn: (g: GroupSummary) => api.decideApplication(tenantId, g.id, 'restore', g.version),
    onMutate: () => setError(null),
    onSuccess: reloadList,
    onError: (e) => {
      // The list may be out of date (another person acted): read it again, never retry.
      setError({ text: groupProblem(e), reload: e instanceof ApiError && e.status === 409 })
      reloadList()
    },
  })
  const entry: ConnectionGroups | undefined = list.data?.find((c) => c.connectionId === connectionId)
  const state = entry?.build.state
  // Once the build is done, read once more so the groups appear.
  const [waited, setWaited] = useState(false)
  useEffect(() => {
    if (state !== 'pending') return
    const timer = setTimeout(() => setWaited(true), POLL_FOR_MS)
    return () => clearTimeout(timer)
  }, [state])

  if (list.isLoading) return <p className="mt-4 text-sm text-secondary">Loading applications…</p>
  if (list.error) return <div className="mt-4"><Alert tone="error">{groupProblem(list.error)}</Alert></div>
  if (!entry || state === 'none') return null
  const groups = entry.groups
  const review = sort(groups.filter((g) => g.status === 'suggested' && !g.shared))
  const confirmed = sort(groups.filter((g) => g.status === 'confirmed' && !g.shared))
  const shared = sort(groups.filter((g) => g.shared))
  const rejected = groups.filter((g) => g.status === 'rejected')
  const names = new Map(groups.map((g) => [g.id, g.name]))
  return (
    <div className="mt-6 flex flex-col gap-5 text-sm">
      <h2 className="sr-only">Applications in this account</h2>
      {state === 'pending' && (
        <Alert tone="info">
          {waited
            ? 'Grouping is taking longer than usual. Reload the page in a few minutes.'
            : "Grouping your resources. This page updates when it's ready."}
        </Alert>
      )}
      {state === 'stale' && <Alert tone="warning">Grouping is out of date; we retry every hour.</Alert>}
      {costEntry && costEntry.state !== 'none' && (
        <CostSummary tenantId={tenantId} entry={costEntry} label={label} currency={me?.currency ?? 'USD'} />
      )}
      {error && (
        <Alert tone="error">
          <span>{error.text}</span>
          {/* A space, not only a margin: the alert is read as one text ("latest.Reload"). */}
          {error.reload && (
            <>
              {' '}
              <Button
                variant="secondary"
                className="ml-2 h-8"
                onClick={() => {
                  setError(null)
                  reloadList()
                }}
              >
                Reload
              </Button>
            </>
          )}
        </Alert>
      )}
      <Section title="To review" count={review.length}>
        {review.length === 0 ? (
          <p className="text-secondary">Nothing to review.</p>
        ) : (
          <ul aria-label="Groups to review">
            {review.map((g) => (
              <Row key={g.id} group={g} cost={cost(g)}>
                {g.edited && <span className="text-secondary">Changed by you</span>}
                <DiagramLink group={g} />
              </Row>
            ))}
          </ul>
        )}
      </Section>
      <Section title="Applications">
        {confirmed.length === 0 ? (
          <p className="text-secondary">No confirmed applications yet. Confirm a group to add it here.</p>
        ) : (
          <ul aria-label="Confirmed applications">
            {confirmed.map((g) => (
              <Row key={g.id} group={g} cost={cost(g)}>
                {g.newSinceConfirmed > 0 && (
                  <span className="rounded-sm bg-warning-soft px-2 py-0.5 text-warning-ink">
                    {plural(g.newSinceConfirmed, 'new since you confirmed', 'new since you confirmed')}
                  </span>
                )}
                {!g.answered && (
                  <Link
                    to="/applications/$groupId"
                    params={{ groupId: g.id }}
                    hash="four-questions"
                    className="text-link underline"
                  >
                    Answer the four questions<span className="sr-only"> for {g.name}</span>
                  </Link>
                )}
                <DiagramLink group={g} />
              </Row>
            ))}
          </ul>
        )}
      </Section>
      {shared.length > 0 && (
        <Section title="Shared">
          <p className="text-secondary">Resources more than one application uses. Cloudoptics keeps these.</p>
          <ul aria-label="Shared groups">
            {shared.map((g) => (
              <Row key={g.id} group={g} cost={cost(g)} />
            ))}
          </ul>
        </Section>
      )}
      <Section title="Not in an application">
        {entry.notInApplication.length === 0 ? (
          <p className="text-secondary">Every resource we found is in an application.</p>
        ) : (
          <ul aria-label="Not in an application">
            {entry.notInApplication.map((l) => (
              <li key={`${l.accountId}:${l.region ?? 'global'}`}>
                {plural(l.count, 'resource', 'resources')} in account {l.accountId}, {l.region ?? 'global'}
              </li>
            ))}
          </ul>
        )}
      </Section>
      {rejected.length > 0 && (
        <section className="flex flex-col gap-1">
          <h3>
            <button
              type="button"
              aria-expanded={showRejected}
              aria-controls={`rejected-${connectionId}`}
              onClick={() => setShowRejected((v) => !v)}
              className="inline-flex items-center gap-1 font-medium text-link underline-offset-2 hover:underline"
            >
              {showRejected ? <ChevronDown size={16} aria-hidden="true" /> : <ChevronRight size={16} aria-hidden="true" />}
              Rejected ({rejected.length.toLocaleString()})
            </button>
          </h3>
          {showRejected && (
            <ul id={`rejected-${connectionId}`} aria-label="Rejected groups">
              {rejected.map((g) => (
                <Row key={g.id} group={g}>
                  {g.mergedInto && (
                    <span className="text-secondary">Merged into {names.get(g.mergedInto) ?? 'another group'}</span>
                  )}
                  {canWrite && (
                    <Button
                      variant="secondary"
                      className={cx('h-8')}
                      aria-label={`Restore ${g.name}`}
                      onClick={() => restore.mutate(g)}
                      disabled={restore.isPending}
                    >
                      Restore
                    </Button>
                  )}
                </Row>
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  )
}
