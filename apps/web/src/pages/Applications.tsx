import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { Circle, CircleCheck, Hourglass, RefreshCw, TriangleAlert } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import { LAST_CHECK_ITEM, type MapAccess, type MapCoverage, type MapUpdate } from '../api/costmap'
import { ApiError, type Connection } from '../api/types'
import { useApi } from '../app/context'
import { Alert, Button, Card, cx } from '../components/ui'
import { connectionLabel, isAwsConsoleUrl } from '../lib/providers'
import { GroupList } from './applications/GroupList'
import { useWorkspace } from './Workspace'

// The application map's opt-in and discovery status (ADR-023 sections 2, 9 and 11). Buttons are
// hidden by role here; the server decides, and a refusal is shown in plain words.

const READS = [
  'The names, tags and basic settings of your servers, databases, load balancers, queues and buckets. Lambda functions are only counted.',
  'How they link to each other, such as which load balancer sends traffic to which server.',
  'Which Regions you use.',
]
const NEVER_READS = [
  'Files in your buckets, or rows in your tables.',
  'Secrets, passwords, keys and parameters.',
  'Instance start-up scripts, function settings, log contents and queue messages.',
  'Who is subscribed to a topic, and the records in your DNS zones.',
]
const NOTHING_CHANGES = 'The role can only look. It never changes anything in your account.'

const PILL: Record<MapAccess, { label: string; style: string; Icon: typeof CircleCheck }> = {
  off: { label: 'Off', style: 'bg-surface-2 text-secondary', Icon: Circle },
  requested: { label: 'Waiting for AWS', style: 'bg-accent-soft text-primary', Icon: Hourglass },
  on: { label: 'On', style: 'bg-good-soft text-good-ink', Icon: CircleCheck },
  lost: { label: 'Access lost', style: 'bg-warning-soft text-warning-ink', Icon: TriangleAlert },
}

const when = (iso: string) =>
  new Date(iso).toLocaleString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' })

/** How long a status message stays in the live region before it is cleared. */
export const MESSAGE_MS = 8_000

const kindName = (kind: string) => kind.replaceAll('_', ' ')
const plural = (n: number, one: string, many: string) => `${n.toLocaleString()} ${n === 1 ? one : many}`

/** A refused or failed request, in words a person can act on. */
function problem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'You are not allowed to do this. Ask a workspace admin.'
    if (error.status === 404) return 'Cloudoptics could not find this AWS account any more. Reload the page and try again.'
    return error.message
  }
  return 'Something went wrong. Try again.'
}

/** Applications: turn the application map on, and see what the last discovery found. */
export function Applications() {
  const api = useApi()
  const qc = useQueryClient()
  const { me, tenantId, connections } = useWorkspace()
  const role = me?.memberships.find((m) => m.tenantId === tenantId)?.role
  const canAdmin = role === 'admin'
  const canRefresh = role === 'admin' || role === 'member'
  const [message, setMessage] = useState('')
  const [error, setError] = useState<string | null>(null)
  const coverage = useQuery({
    queryKey: ['map-coverage', tenantId],
    queryFn: () => api.mapCoverage(tenantId as string),
    enabled: tenantId !== null,
    // While AWS is being updated, follow the role check to its result.
    refetchInterval: (q) => (q.state.data?.some((c) => c.mapAccess === 'requested') ? 5_000 : false),
  })
  const refresh = useMutation({
    mutationFn: () => api.refreshMap(tenantId as string),
    onMutate: () => {
      setError(null)
      setMessage('')
    },
    onSuccess: (r) => {
      setMessage(r.queued > 0 ? 'Queued for discovery' : 'Nothing to refresh: no AWS account has the map on.')
      void qc.invalidateQueries({ queryKey: ['map-coverage', tenantId] })
    },
    onError: (e) => setError(problem(e)),
  })

  // A status line is for the moment it is said; clear it after a while.
  useEffect(() => {
    if (!message) return
    const timer = setTimeout(() => setMessage(''), MESSAGE_MS)
    return () => clearTimeout(timer)
  }, [message])

  // Say it when a role check finishes while the page is open.
  const seen = useRef(new Map<string, MapAccess>())
  useEffect(() => {
    for (const c of coverage.data ?? []) {
      const before = seen.current.get(c.connectionId)
      if (before === 'requested' && c.mapAccess === 'on') setMessage('We checked the role: the application map is on.')
      seen.current.set(c.connectionId, c.mapAccess)
    }
  }, [coverage.data])

  if (tenantId === null) return null
  const items = coverage.data ?? []
  const labels = new Map((connections.data ?? []).map((c) => [c.id, c]))
  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">Applications</h1>
          <p className="text-sm text-secondary">
            The application map shows how your AWS resources fit together. It reads your account once a day, and you can
            refresh it.
          </p>
        </div>
        {canRefresh && items.some((c) => c.mapAccess === 'on') && (
          <Button variant="secondary" onClick={() => refresh.mutate()} disabled={refresh.isPending}>
            <RefreshCw size={16} aria-hidden="true" /> Refresh
          </Button>
        )}
      </div>
      <div aria-live="polite" aria-atomic="true" className="min-h-5 text-sm text-secondary">
        {message}
      </div>
      {error && <Alert tone="error">{error}</Alert>}
      {coverage.isLoading && <p className="text-sm text-secondary">Loading…</p>}
      {coverage.error && <Alert tone="error">{problem(coverage.error)}</Alert>}
      {coverage.data?.length === 0 && (
        <Alert tone="info">
          Connect an AWS account to use the application map. <Link to="/settings/connections" className="underline">Go to Connections</Link>
        </Alert>
      )}
      {items.map((c) => (
        <MapCard
          key={c.connectionId}
          tenantId={tenantId}
          coverage={c}
          connection={labels.get(c.connectionId)}
          canAdmin={canAdmin}
          canWrite={canRefresh}
          onError={setError}
        />
      ))}
    </div>
  )
}

function MapCard({
  tenantId,
  coverage: c,
  connection,
  canAdmin,
  canWrite,
  onError,
}: {
  tenantId: string
  coverage: MapCoverage
  connection: Connection | undefined
  canAdmin: boolean
  canWrite: boolean
  onError: (message: string | null) => void
}) {
  const api = useApi()
  const qc = useQueryClient()
  const [update, setUpdate] = useState<MapUpdate | null>(null)
  const enable = useMutation({
    mutationFn: () => api.enableMap(tenantId, c.connectionId),
    onMutate: () => onError(null),
    onSuccess: (r) => {
      // The server builds the link; open it only when it still points at the AWS console.
      if (!isAwsConsoleUrl(r.updateUrl)) {
        onError('Cloudoptics got an unexpected link from the server, so it did not open it. Try again later.')
        return
      }
      setUpdate(r)
      window.open(r.updateUrl, '_blank', 'noopener,noreferrer')
      void qc.invalidateQueries({ queryKey: ['map-coverage', tenantId] })
    },
    onError: (e) => onError(problem(e)),
  })
  const pill = PILL[c.mapAccess]
  const canSet = canAdmin && (c.mapAccess === 'off' || c.mapAccess === 'lost')
  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <h2 className="text-lg font-semibold">
          {connection ? connectionLabel(connection) : 'AWS account'}
        </h2>
        <span className={cx('inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium', pill.style)}>
          <pill.Icon size={14} aria-hidden="true" /> {pill.label}
        </span>
      </div>
      {c.mapAccess === 'requested' && (
        <div className="mt-4 flex flex-col gap-1 text-sm">
          <p>Waiting for AWS: finish the steps there, then we check the role.</p>
          <p className="text-secondary">{c.mapCheckedAt ? `Last checked ${when(c.mapCheckedAt)}.` : 'Not checked yet.'}</p>
          {canAdmin && (
            <div className="mt-2">
              <Button variant="secondary" onClick={() => enable.mutate()} disabled={enable.isPending}>
                Show the steps again
              </Button>
            </div>
          )}
        </div>
      )}
      {c.mapAccess === 'lost' && (
        <div className="mt-4">
          <Alert tone="warning">
            <TriangleAlert size={16} aria-hidden="true" className="mr-2 inline align-text-bottom" />
            <span>
              Access to the map was lost: the map role is no longer reachable. It may have been turned off or deleted
              in AWS.
            </span>
            {c.latest && <span> The last map we drew is below.</span>}
          </Alert>
        </div>
      )}
      {(c.mapAccess === 'off' || c.mapAccess === 'lost') && <WhatTheRoleReads />}
      {canSet && (
        <div className="mt-4">
          <Button onClick={() => enable.mutate()} disabled={enable.isPending}>
            Update AWS setup
          </Button>
        </div>
      )}
      {!canAdmin && (c.mapAccess === 'off' || c.mapAccess === 'lost') && (
        <p className="mt-4 text-sm text-secondary">Only a workspace admin can update the AWS setup.</p>
      )}
      {update && <UpdateSteps url={update.updateUrl} link={update.link} />}
      {c.latest && <Discovery latest={c.latest} lastRun={c.lastRun} />}
      {!c.latest && c.mapAccess === 'on' && (
        <p className="mt-4 text-sm text-secondary">No discovery has finished yet. Use Refresh to queue one.</p>
      )}
      {(c.mapAccess === 'on' || c.mapAccess === 'lost') && c.latest && (
        <GroupList
          tenantId={tenantId}
          connectionId={c.connectionId}
          canWrite={canWrite}
          label={connection ? connectionLabel(connection) : `AWS connection ${c.connectionId.slice(0, 8)}`}
        />
      )}
    </Card>
  )
}

function WhatTheRoleReads() {
  return (
    <div className="mt-4 grid gap-4 text-sm sm:grid-cols-2">
      <div>
        <h3 className="font-medium">What the map role reads</h3>
        <ul className="mt-1 list-disc pl-5 text-secondary">
          {READS.map((t) => (
            <li key={t}>{t}</li>
          ))}
        </ul>
      </div>
      <div>
        <h3 className="font-medium">What the map role never reads</h3>
        <ul className="mt-1 list-disc pl-5 text-secondary">
          {NEVER_READS.map((t) => (
            <li key={t}>{t}</li>
          ))}
        </ul>
      </div>
      <p className="text-secondary sm:col-span-2">{NOTHING_CHANGES}</p>
    </div>
  )
}

function UpdateSteps({ url, link }: { url: string; link: MapUpdate['link'] }) {
  if (link === 'move') {
    // An older stack cannot take the map: the link creates the single access stack, map on.
    return (
      <div className="mt-4 text-sm">
        <p>
          AWS opened in a new tab. If it did not,{' '}
          <a className="text-link underline" href={url} target="_blank" rel="noopener noreferrer">
            open the new stack in AWS
          </a>
          .
        </p>
        <ol aria-label="Steps in AWS" className="mt-2 list-decimal pl-5">
          <li>
            The page that opened creates the single CloudOptics stack, which replaces your older stacks. Keep every
            value it shows.
          </li>
          <li>
            Check that <code>EnableApplicationMap</code> is <code>true</code>: it is already set.
          </li>
          <li>Tick the box that says AWS may create IAM resources, then choose Create stack.</li>
        </ol>
        <p className="mt-2 text-secondary">
          When AWS finishes, we check the role and remove the old stacks for you. Your costs and history stay. This
          page updates by itself.
        </p>
      </div>
    )
  }
  return (
    <div className="mt-4 text-sm">
      <p>
        AWS opened in a new tab. If it did not,{' '}
        <a className="text-link underline" href={url} target="_blank" rel="noopener noreferrer">
          open the stack in AWS
        </a>
        .
      </p>
      <ol aria-label="Steps in AWS" className="mt-2 list-decimal pl-5">
        <li>On the page that opened, choose to update the stack and keep the template it shows.</li>
        <li>
          Set <code>EnableApplicationMap</code> to <code>true</code>.
        </li>
        <li>Tick the box that says AWS may create IAM resources, then choose Submit.</li>
      </ol>
      <p className="mt-2 text-secondary">When AWS finishes, we check the role. This page updates by itself.</p>
    </div>
  )
}

function FailedLast({ lastRun, line }: { lastRun: MapCoverage['lastRun']; line: string | null }) {
  // The server's own words when it sent them; otherwise a failed newest run still says so.
  const text = line ?? (lastRun?.status === 'failed' ? 'The last check failed.' : null)
  if (!text) return null
  return (
    <div className="mt-4">
      <Alert tone="warning">
        <TriangleAlert size={16} aria-hidden="true" className="mr-2 inline align-text-bottom" />
        <span>{text}</span>
      </Alert>
    </div>
  )
}

function Discovery({ latest, lastRun }: { latest: NonNullable<MapCoverage['latest']>; lastRun: MapCoverage['lastRun'] }) {
  // No earlier good map: the newest run failed, so there is nothing to show as a result.
  if (latest.status === 'failed') {
    return (
      <FailedLast
        lastRun={null}
        line="The last check failed, so there is no map to show yet. Use Refresh to try again."
      />
    )
  }
  const warning = latest.couldntSee.find((l) => l.item === LAST_CHECK_ITEM)?.detail ?? null
  const failedNewer = lastRun?.status === 'failed' && Date.parse(lastRun.startedAt) > Date.parse(latest.startedAt)
  const list = latest.couldntSee.filter((l) => l.item !== LAST_CHECK_ITEM)
  const kinds = Object.entries(latest.countsByKind).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
  return (
    <div className="mt-4 flex flex-col gap-4 text-sm">
      <FailedLast lastRun={failedNewer ? lastRun : null} line={warning} />
      <div>
        <h3 className="font-medium">Last discovery</h3>
        <dl className="mt-1 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
          <dt className="text-secondary">When</dt>
          <dd>{when(latest.finishedAt ?? latest.startedAt)}</dd>
          <dt className="text-secondary">Result</dt>
          <dd>{latest.status === 'succeeded' ? 'Finished' : 'Finished, with some things we could not see'}</dd>
          <dt className="text-secondary">Regions</dt>
          <dd>{latest.regions.join(', ') || 'None'}</dd>
          <dt className="text-secondary">Found</dt>
          <dd>{plural(latest.nodeCount, 'resource', 'resources')}</dd>
        </dl>
        {kinds.length > 0 && (
          <ul aria-label="Resources found, by kind" className="mt-2 flex flex-wrap gap-2">
            {kinds.map(([kind, n]) => (
              <li key={kind} className="rounded-sm bg-surface-2 px-2 py-1">
                <span>{kindName(kind)}</span> <span className="font-medium">{n.toLocaleString()}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      <div>
        <h3 className="font-medium">What we couldn&apos;t see</h3>
        <ul aria-label="What we couldn't see" className="mt-1 flex flex-col gap-1">
          {list.map((l) => (
            <li key={l.item}>
              <span className="font-medium">{l.item}</span>
              <span className="block text-secondary">{l.detail}</span>
            </li>
          ))}
        </ul>
      </div>
    </div>
  )
}
