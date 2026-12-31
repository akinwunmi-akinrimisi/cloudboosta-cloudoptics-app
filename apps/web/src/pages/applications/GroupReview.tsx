import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ArrowLeft } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'

import type { GroupDetail, GroupEdit, GroupMember, GroupSummary } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, Card, Field, cx } from '../../components/ui'
import { useWorkspace } from '../Workspace'
import { CouldntSeePanel } from '../../diagram/CouldntSeePanel'
import { CostPanel } from './CostPanel'
import { useCostMoney } from './CostSummary'
import { FourQuestions } from './FourQuestions'
import { HowItRuns } from './HowItRuns'
import { TuneMoves } from './TuneMoves'
import { OtherWays } from './OtherWays'
import { applicationsKey, useApplications } from './GroupList'
import { STATUS_LABEL, groupProblem, kindLabel, nodeName, plural, sourceLine, where } from './words'

// ADR-023 screen 3: review one group. Every write sends the version the screen was drawn from; a
// 409 shows the server's words with Reload and is never retried. Viewers see it all, with no
// buttons.

export const MAX_MERGE = 5
const STATUS_STYLE: Record<GroupDetail['status'], string> = {
  suggested: 'bg-accent-soft text-primary',
  confirmed: 'bg-good-soft text-good-ink',
  rejected: 'bg-surface-2 text-secondary',
}

export const groupKey = (tenantId: string | null, groupId: string) => ['map-application', tenantId, groupId] as const

export function GroupReview({ groupId }: { groupId: string }) {
  const api = useApi()
  const { me, tenantId } = useWorkspace()
  const role = me?.memberships.find((m) => m.tenantId === tenantId)?.role
  const canWrite = role === 'admin' || role === 'member'
  const detail = useQuery({
    queryKey: groupKey(tenantId, groupId),
    queryFn: () => api.getApplication(tenantId as string, groupId),
    enabled: tenantId !== null,
  })
  if (tenantId === null) return null
  return (
    <div className="flex flex-col gap-6">
      <Link to="/applications" className="inline-flex items-center gap-1 text-sm text-link underline">
        <ArrowLeft size={16} aria-hidden="true" /> All applications
      </Link>
      {detail.isLoading && <p className="text-sm text-secondary">Loading…</p>}
      {detail.error && <Alert tone="error">{groupProblem(detail.error)}</Alert>}
      {detail.data && (
        <Review key={detail.data.id} tenantId={tenantId} group={detail.data} canWrite={canWrite} role={role} />
      )}
    </div>
  )
}

function Review({ tenantId, group: g, canWrite, role }: { tenantId: string; group: GroupDetail; canWrite: boolean; role: string | undefined }) {
  const { tenant } = useWorkspace()
  // Questions 5 and 6 are asked, and sent back, only when the workspace has deployment advice AND
  // the API's answers carry both fields (an API without them would refuse or forget them).
  const deploy =
    tenant.data?.deployAdvice === true &&
    g.answers !== null &&
    'replaceable' in g.answers &&
    'firstRequestDelay' in g.answers
  const { show } = useCostMoney()
  const api = useApi()
  const qc = useQueryClient()
  const list = useApplications(tenantId)
  const canEdit = canWrite && !g.shared && g.status !== 'rejected'
  const [name, setName] = useState(g.name)
  const [excluded, setExcluded] = useState<Set<string>>(new Set())
  const [added, setAdded] = useState<Set<string>>(new Set())
  const [adding, setAdding] = useState(false)
  const [merging, setMerging] = useState(false)
  const [mergeWith, setMergeWith] = useState<Set<string>>(new Set())
  const [error, setError] = useState<{ text: string; reload: boolean } | null>(null)
  const [message, setMessage] = useState('')
  // A new version from the server (our own write, a Reload, a refetch): the form starts again
  // from it, so it never shows an old name or sends what another person already changed.
  const [drawn, setDrawn] = useState(g.version)
  if (g.version !== drawn) {
    setDrawn(g.version)
    setName(g.name)
    setExcluded(new Set())
    setAdded(new Set())
    setMergeWith(new Set())
  }

  const nameChanged = name.trim() !== '' && name.trim() !== g.name
  const dirty = nameChanged || excluded.size > 0 || added.size > 0
  const members = g.members.filter((m) => m.role === 'member')
  const uses = g.members.filter((m) => m.role === 'shared_use')
  const byId = useMemo(() => new Map(g.members.map((m) => [m.nodeId, m])), [g.members])
  const inferred = g.edges.filter((e) => e.provenance === 'inferred' && byId.has(e.src) && byId.has(e.dst))
  const fresh = members.filter((m) => m.newSinceConfirmed)
  const candidates: GroupSummary[] = (list.data?.find((c) => c.connectionId === g.connectionId)?.groups ?? []).filter(
    (o) => o.id !== g.id && !o.shared && (o.status === 'suggested' || o.status === 'confirmed'),
  )

  const done = (result: GroupDetail, said: string) => {
    qc.setQueryData(groupKey(tenantId, g.id), result)
    setName(result.name)
    setExcluded(new Set())
    setAdded(new Set())
    setMergeWith(new Set())
    setAdding(false)
    setMerging(false)
    void qc.invalidateQueries({ queryKey: applicationsKey(tenantId) })
    setMessage(said)
  }
  const failed = (e: unknown) =>
    setError({ text: groupProblem(e), reload: e instanceof ApiError && e.status === 409 })
  const write = useMutation({
    mutationFn: async ({ run }: { run: () => Promise<GroupDetail>; said: string }) => run(),
    onMutate: () => {
      setError(null)
      setMessage('')
    },
    onSuccess: (result, { said }) => done(result, said),
    onError: failed,
  })
  const busy = write.isPending

  useEffect(() => {
    if (!message) return
    const timer = setTimeout(() => setMessage(''), 8_000)
    return () => clearTimeout(timer)
  }, [message])

  const save = () => {
    const body: GroupEdit = { version: g.version }
    if (nameChanged) body.name = name.trim()
    if (added.size) body.include = [...added].sort()
    if (excluded.size) body.exclude = [...excluded].sort()
    write.mutate({ run: () => api.editApplication(tenantId, g.id, body), said: 'Changes saved.' })
  }
  const decide = (action: 'confirm' | 'reject' | 'restore', said: string) =>
    write.mutate({ run: () => api.decideApplication(tenantId, g.id, action, g.version), said })
  const reload = () => {
    setError(null)
    setName(g.name)
    setExcluded(new Set())
    setAdded(new Set())
    void qc.invalidateQueries({ queryKey: groupKey(tenantId, g.id) })
    void qc.invalidateQueries({ queryKey: applicationsKey(tenantId) })
  }
  const toggle = (set: Set<string>, id: string, on: boolean) => {
    const next = new Set(set)
    if (on) next.add(id)
    else next.delete(id)
    return next
  }

  return (
    <>
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold break-words">{g.name}</h1>
          <span className={cx('rounded-full px-2.5 py-0.5 text-xs font-medium', STATUS_STYLE[g.status])}>
            {STATUS_LABEL[g.status]}
          </span>
        </div>
        <p className="text-sm text-secondary">{sourceLine(g)}</p>
        {g.status !== 'rejected' && (
          <p className="text-sm">
            <Link to="/applications/$groupId/diagram" params={{ groupId: g.id }} className="text-link underline">
              View diagram
            </Link>
          </p>
        )}
        {g.linked.length > 0 && (
          <p className="text-sm">
            Also:{' '}
            {g.linked.map((l, i) => (
              <span key={l.id}>
                {i > 0 && ', '}
                <Link to="/applications/$groupId" params={{ groupId: l.id }} className="text-link underline">
                  {l.name}
                </Link>
              </span>
            ))}
          </p>
        )}
        {g.mergedInto && <p className="text-sm text-secondary">This group was merged into another one.</p>}
      </div>
      <div aria-live="polite" aria-atomic="true" className="min-h-5 text-sm text-secondary">
        {message}
      </div>
      {error && (
        <Alert tone="error">
          <span>{error.text}</span>
          {/* A space, not only a margin: the alert is read as one text ("latest.Reload"). */}
          {error.reload && (
            <>
              {' '}
              <Button variant="secondary" className="ml-2 h-8" onClick={reload}>
                Reload
              </Button>
            </>
          )}
        </Alert>
      )}

      <Card>
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          {canEdit ? (
            <Field label="Application name" value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
          ) : (
            <div className="text-sm">
              <span className="font-medium">Application name</span>
              <span className="block break-words">{g.name}</span>
            </div>
          )}
          <div className="text-sm">
            <span className="font-medium">Resources</span>
            <span className="block">
              {plural(g.memberCount, 'resource', 'resources')}
              {g.memberCount === 0 && g.status === 'confirmed' && '. No resources found in the latest map.'}
            </span>
          </div>
        </div>

        {fresh.length > 0 && (
          <div className="mt-4 rounded-sm bg-warning-soft p-3 text-sm text-warning-ink">
            <p className="font-medium">New since you confirmed</p>
            <ul className="mt-1 list-disc pl-5">
              {fresh.map((m) => (
                <li key={m.nodeId}>
                  {nodeName(m)} ({kindLabel(m.kind)})
                </li>
              ))}
            </ul>
            {canEdit && (
              <Button
                variant="secondary"
                className="mt-2 h-8"
                disabled={busy}
                onClick={() =>
                  write.mutate({
                    run: () => api.editApplication(tenantId, g.id, { version: g.version, acknowledge: true }),
                    said: 'Marked as seen.',
                  })
                }
              >
                Mark as seen
              </Button>
            )}
          </div>
        )}
        {g.goneSinceConfirmed > 0 && (
          <p className="mt-4 text-sm text-secondary">
            {plural(g.goneSinceConfirmed, 'resource is', 'resources are')} no longer in the latest map.
          </p>
        )}

        <h2 className="mt-6 font-medium">Resources in this group</h2>
        {members.length === 0 ? (
          <p className="mt-1 text-sm text-secondary">No resources in the latest map.</p>
        ) : (
          <div className="mt-2 overflow-x-auto" role="region" aria-label={`Resources in ${g.name}`} tabIndex={0}>
            <table className="w-full text-left text-sm">
              <thead className="text-secondary">
                <tr>
                  <th scope="col" className="py-2 pr-3 font-medium">Resource</th>
                  <th scope="col" className="py-2 pr-3 font-medium">Type</th>
                  <th scope="col" className="py-2 pr-3 font-medium">Where</th>
                  <th scope="col" className="py-2 pr-3 font-medium">Why included</th>
                  {canEdit && <th scope="col" className="py-2 font-medium">Exclude</th>}
                </tr>
              </thead>
              <tbody>
                {members.map((m) => (
                  <MemberRow
                    key={m.nodeId}
                    m={m}
                    canEdit={canEdit}
                    excluded={excluded.has(m.nodeId)}
                    onExclude={(on) => setExcluded((s) => toggle(s, m.nodeId, on))}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
        {g.truncated && (
          <p className="mt-2 text-sm text-secondary">This list shows the first 2,000 resources.</p>
        )}

        {uses.length > 0 && (
          <>
            <h2 id={`uses-${g.id}`} className="mt-6 font-medium">
              Shared resources it uses
            </h2>
            <ul aria-labelledby={`uses-${g.id}`} className="mt-1 flex flex-col gap-1 text-sm">
              {uses.map((m) => (
                <li key={m.nodeId}>
                  <span className="font-medium">{nodeName(m)}</span> ({kindLabel(m.kind)})
                  {/* S22: configuration is fact; an inference says how sure it is. */}
                  {m.confidence === 'low' && (
                    <span className="text-secondary">: possible. Only a security group that allows itself links them.</span>
                  )}
                  {(m.confidence === 'medium' || m.confidence === 'high') && (
                    <span className="text-secondary">: probably uses it (from security group rules).</span>
                  )}
                </li>
              ))}
            </ul>
          </>
        )}

        {inferred.length > 0 && (
          <>
            <h2 className="mt-6 font-medium">Links we inferred</h2>
            <ul className="mt-1 flex flex-col gap-1 text-sm">
              {inferred.map((e) => (
                <li key={`${e.src}>${e.dst}`}>
                  {nodeName(byId.get(e.src)!)} {e.confidence === 'low' ? 'possibly uses' : 'probably uses'}{' '}
                  {nodeName(byId.get(e.dst)!)} (from security group rules)
                </li>
              ))}
            </ul>
          </>
        )}

        {canEdit && (
          <div className="mt-6 flex flex-col gap-2">
            <div>
              <Button
                variant="secondary"
                aria-expanded={adding}
                aria-controls="add-resources"
                onClick={() => setAdding((v) => !v)}
              >
                Add resources
              </Button>
            </div>
            {adding && (
              <fieldset id="add-resources" className="rounded-sm border border-border p-3 text-sm">
                <legend className="px-1 font-medium">Not in an application</legend>
                {g.addable.length === 0 ? (
                  <p className="text-secondary">Every resource we found is in an application.</p>
                ) : (
                  <ul className="grid grid-cols-1 gap-1 sm:grid-cols-2">
                    {g.addable.map((n) => (
                      <li key={n.nodeId}>
                        <label className="inline-flex items-start gap-2 break-words">
                          <input
                            type="checkbox"
                            className="mt-1"
                            checked={added.has(n.nodeId)}
                            onChange={(e) => setAdded((s) => toggle(s, n.nodeId, e.target.checked))}
                          />
                          <span>
                            {nodeName(n)} <span className="text-secondary">({kindLabel(n.kind)})</span>
                          </span>
                        </label>
                      </li>
                    ))}
                  </ul>
                )}
                {g.addableTruncated && (
                  <p className="mt-2 text-secondary">
                    Showing the first 500. Add some and save, and the next ones appear here.
                  </p>
                )}
              </fieldset>
            )}
          </div>
        )}

        {canEdit && candidates.length > 0 && (
          <div className="mt-4 flex flex-col gap-2">
            <div>
              <Button
                variant="secondary"
                aria-expanded={merging}
                aria-controls="merge-with"
                onClick={() => setMerging((v) => !v)}
              >
                Merge with…
              </Button>
            </div>
            {merging && (
              <fieldset id="merge-with" className="rounded-sm border border-border p-3 text-sm">
                <legend className="px-1 font-medium">Merge into {g.name}</legend>
                <p className="text-secondary">
                  The groups you choose become part of this one. You can choose up to {MAX_MERGE}.
                </p>
                <ul className="mt-2 flex flex-col gap-1">
                  {candidates.map((o) => (
                    <li key={o.id}>
                      <label className="inline-flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={mergeWith.has(o.id)}
                          disabled={!mergeWith.has(o.id) && mergeWith.size >= MAX_MERGE}
                          onChange={(e) => setMergeWith((s) => toggle(s, o.id, e.target.checked))}
                        />
                        {o.name} <span className="text-secondary">({STATUS_LABEL[o.status].toLowerCase()})</span>
                      </label>
                    </li>
                  ))}
                </ul>
                <Button
                  className="mt-3"
                  disabled={busy || mergeWith.size === 0}
                  onClick={() => {
                    const others = candidates.filter((o) => mergeWith.has(o.id)).map((o) => ({ id: o.id, version: o.version }))
                    write.mutate({
                      run: () => api.mergeApplications(tenantId, g.id, g.version, others),
                      said: 'Groups merged.',
                    })
                  }}
                >
                  Merge
                </Button>
              </fieldset>
            )}
          </div>
        )}

        {canWrite && !g.shared && (
          <div className="mt-6 flex flex-wrap gap-2">
            {g.status === 'suggested' && (
              <Button disabled={busy || dirty} onClick={() => decide('confirm', 'Confirmed.')}>
                Confirm
              </Button>
            )}
            {g.status !== 'rejected' && (
              <Button variant="secondary" disabled={busy || !dirty} onClick={save}>
                Save changes
              </Button>
            )}
            {g.status === 'suggested' && (
              <Button variant="secondary" disabled={busy} onClick={() => decide('reject', 'Rejected.')}>
                Reject
              </Button>
            )}
            {g.status === 'confirmed' && (
              <Button variant="secondary" disabled={busy} onClick={() => decide('restore', 'Back in To review.')}>
                Unconfirm
              </Button>
            )}
            {g.status === 'rejected' && (
              <Button variant="secondary" disabled={busy} onClick={() => decide('restore', 'Restored.')}>
                Restore
              </Button>
            )}
          </div>
        )}
        {canWrite && g.status === 'suggested' && dirty && (
          <p className="mt-2 text-sm text-secondary">Save your changes before you confirm.</p>
        )}
      </Card>

      {g.status !== 'rejected' && <CostPanel tenantId={tenantId} group={g} canWrite={canWrite} />}

      {g.status === 'confirmed' && !g.shared && (
        <HowItRuns tenantId={tenantId} groupId={g.id} connectionId={g.connectionId} isAdmin={role === 'admin'} canWrite={canWrite} />
      )}

      {g.status === 'confirmed' && !g.shared && (
        <TuneMoves
          tenantId={tenantId}
          groupId={g.id}
          connectionId={g.connectionId}
          canWrite={canWrite}
          hasDayRate={tenant.data?.engineerDayCost != null}
        />
      )}

      {g.status === 'confirmed' && !g.shared && (
        <OtherWays tenantId={tenantId} groupId={g.id} connectionId={g.connectionId} hasDayRate={tenant.data?.engineerDayCost != null} />
      )}

      {g.status === 'confirmed' && !g.shared && (
        <Card>
          <section id="four-questions" aria-labelledby="four-questions-title" className="flex flex-col gap-3">
            <div>
              <h2 id="four-questions-title" className="font-medium">
                The four questions
              </h2>
              <p className="text-sm text-secondary">
                {g.answers?.complete
                  ? 'You can change these at any time.'
                  : 'Until all four are answered, we only suggest changes that are safe without them.'}
              </p>
            </div>
            <FourQuestions
              tenantId={tenantId}
              groupId={g.id}
              answers={g.answers}
              canWrite={canWrite}
              deploy={deploy}
              onSaved={(answers) => {
                qc.setQueryData(groupKey(tenantId, g.id), { ...g, answers, answered: answers.complete })
                void qc.invalidateQueries({ queryKey: applicationsKey(tenantId) })
              }}
              onReload={() => void qc.invalidateQueries({ queryKey: groupKey(tenantId, g.id) })}
            />
          </section>
        </Card>
      )}

      <CouldntSeePanel lines={g.couldntSee} label={g.name} show={show} />
    </>
  )
}

function MemberRow({
  m,
  canEdit,
  excluded,
  onExclude,
}: {
  m: GroupMember
  canEdit: boolean
  excluded: boolean
  onExclude: (on: boolean) => void
}) {
  return (
    <tr className={cx('border-t border-border align-top', excluded && 'text-secondary line-through')}>
      <td className="py-2 pr-3">
        <span className="font-medium break-words">{nodeName(m)}</span>
        {m.name && <span className="block text-xs break-all text-secondary">{m.shortId}</span>}
        {m.newSinceConfirmed && (
          <span className="mt-1 inline-block rounded-sm bg-warning-soft px-1.5 text-xs text-warning-ink">New</span>
        )}
      </td>
      <td className="py-2 pr-3">{kindLabel(m.kind)}</td>
      <td className="py-2 pr-3">{where(m)}</td>
      <td className="py-2 pr-3">
        {m.reason}
        {m.alsoMatches.length > 0 && (
          <span className="block text-secondary">Also matches {m.alsoMatches.map((a) => a.name).join(', ')}</span>
        )}
      </td>
      {canEdit && (
        <td className="py-2">
          <input
            type="checkbox"
            aria-label={`Exclude ${nodeName(m)}`}
            checked={excluded}
            onChange={(e) => onExclude(e.target.checked)}
          />
        </td>
      )}
    </tr>
  )
}
