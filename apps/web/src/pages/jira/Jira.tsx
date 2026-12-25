// Jira issues from recommendations (PRD v2 4b-JIRA, ADR-033). A lazy chunk: loaded only when the
// workspace has `jiraIssues`, by Settings (admins connect), a recommendation (members create the
// issue) and the sign-in's callback page.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useMemo, useRef, useState } from 'react'

import type { JiraIssueLink, JiraStatus } from '../../api/types'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, Card } from '../../components/ui'
import { dayAndTime } from '../../lib/time'
import { jiraApi } from './api'

/** Where the callback page finds the workspace and state a sign-in was started with. */
export const JIRA_SIGN_IN_KEY = 'cloudoptics.jira-sign-in'

/** The browser leaves for Atlassian. Tests swap it. */
export const browser = {
  go: (url: string): void => window.location.assign(url),
}

const select = 'h-9 rounded-sm border border-border-strong bg-surface-1 px-2 text-sm'
const say = (err: unknown) => (err instanceof ApiError ? err.message : 'Something went wrong. Try again.')

function useJira() {
  const api = useApi()
  return useMemo(() => jiraApi(api), [api])
}

function useStatus(tenantId: string) {
  const jira = useJira()
  return useQuery({ queryKey: ['jira', tenantId], queryFn: () => jira.status(tenantId) })
}

/** Settings, admins: connect a Jira Cloud site, choose the project and the kind of issue. */
export function JiraCard({ tenantId }: { tenantId: string }) {
  const jira = useJira()
  const qc = useQueryClient()
  const status = useStatus(tenantId)
  const set = (s: JiraStatus) => qc.setQueryData(['jira', tenantId], s)
  const connect = useMutation({
    mutationFn: () => jira.startConnect(tenantId),
    onSuccess: ({ authorizeUrl }) => {
      const state = new URL(authorizeUrl).searchParams.get('state')
      sessionStorage.setItem(JIRA_SIGN_IN_KEY, JSON.stringify({ tenantId, state }))
      browser.go(authorizeUrl)
    },
  })
  // Disconnect asks first. Focus goes to the question, back to the button on Cancel, and to the
  // card's heading once disconnected (its section is gone) (WCAG 2.4.3).
  const [confirming, setConfirming] = useState(false)
  const heading = useRef<HTMLHeadingElement>(null)
  const question = useRef<HTMLParagraphElement>(null)
  const disconnectButton = useRef<HTMLButtonElement>(null)
  const backToButton = useRef(false)
  useEffect(() => {
    if (confirming) question.current?.focus()
    else if (backToButton.current) disconnectButton.current?.focus()
    backToButton.current = false
  }, [confirming])
  const disconnect = useMutation({
    mutationFn: () => jira.disconnect(tenantId),
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: ['jira', tenantId] })
      setConfirming(false)
      heading.current?.focus()
    },
  })
  const s = status.data
  return (
    <Card className="flex flex-col gap-3">
      <h2 ref={heading} tabIndex={-1} className="text-base font-semibold">
        Jira
      </h2>
      <p className="text-sm text-secondary">
        Turn a recommendation into a Jira issue with its saving, the evidence and a link back here.
      </p>
      {status.error && <Alert tone="error">{say(status.error)}</Alert>}
      {s && !s.configured && <p className="text-sm text-secondary">Jira is not set up on this Cloudoptics yet.</p>}
      {s?.status === 'reconnect' && (
        <Alert tone="warning">
          Cloudoptics can no longer use the Jira sign-in: Atlassian ended it, or the admin who connected Jira left the workspace or is no
          longer an admin. Connect Jira again.
        </Alert>
      )}
      {s?.status === 'connected' && s.accessRefused && (
        <Alert tone="warning">
          Jira is refusing Cloudoptics’ access: Atlassian may have ended the sign-in, for example if the app was removed from the
          Atlassian account. Connect Jira again.
        </Alert>
      )}
      {connect.error && <Alert tone="error">{say(connect.error)}</Alert>}
      {s?.configured && (s.status !== 'connected' || s.accessRefused) && (
        <div>
          <Button disabled={connect.isPending || connect.isSuccess} onClick={() => connect.mutate()}>
            {connect.isPending || connect.isSuccess ? 'Opening Atlassian…' : 'Connect Jira'}
          </Button>
        </div>
      )}
      {s?.status === 'connected' && (
        <>
          {(s.connectedBy ?? s.lastUsedAt) && (
            <p className="text-sm text-secondary">
              {s.connectedBy && <>Connected by {s.connectedBy}. </>}
              {s.lastUsedAt && <>Last used {dayAndTime(s.lastUsedAt)}. </>}
              Atlassian ends the access if it goes unused for 90 days.
            </p>
          )}
          <Target tenantId={tenantId} status={s} onSaved={set} />
          {disconnect.error && <Alert tone="error">{say(disconnect.error)}</Alert>}
          <p className="text-xs text-muted">
            Disconnect deletes Cloudoptics’ access. Atlassian keeps the app listed under Connected apps in your Atlassian
            account until you remove it there.
          </p>
          {confirming ? (
            <div className="flex flex-col gap-2">
              <p ref={question} tabIndex={-1} className="text-sm font-medium">
                Disconnect Jira? Nobody can create Jira issues until an admin connects it again.
              </p>
              <div className="flex gap-2">
                <Button variant="secondary" disabled={disconnect.isPending} onClick={() => disconnect.mutate()}>
                  Yes, disconnect
                </Button>
                <Button
                  variant="ghost"
                  onClick={() => {
                    backToButton.current = true
                    setConfirming(false)
                  }}
                >
                  Cancel
                </Button>
              </div>
            </div>
          ) : (
            <div>
              <Button ref={disconnectButton} variant="secondary" onClick={() => setConfirming(true)}>
                Disconnect Jira
              </Button>
            </div>
          )}
        </>
      )}
    </Card>
  )
}

function Target({ tenantId, status, onSaved }: { tenantId: string; status: JiraStatus; onSaved: (s: JiraStatus) => void }) {
  const jira = useJira()
  const [site, setSite] = useState(status.site?.id ?? status.sites[0]?.id ?? '')
  const [project, setProject] = useState(status.project?.id ?? '')
  const [kind, setKind] = useState(status.issueType?.id ?? '')
  const projects = useQuery({
    queryKey: ['jira-projects', tenantId, site],
    queryFn: () => jira.projects(tenantId, site),
    enabled: site !== '',
  })
  const kinds = useQuery({
    queryKey: ['jira-kinds', tenantId, site, project],
    queryFn: () => jira.issueTypes(tenantId, site, project),
    enabled: site !== '' && project !== '',
  })
  const save = useMutation({
    mutationFn: () => jira.setTarget(tenantId, { siteId: site, projectId: project, issueTypeId: kind }),
    onSuccess: onSaved,
  })
  return (
    <form
      className="flex flex-col gap-3"
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate()
      }}
    >
      {status.ready && (
        <p className="text-sm">
          New issues go to <strong>{status.project?.name}</strong> ({status.issueType?.name}) on{' '}
          <a className="text-link underline" href={status.site?.url} target="_blank" rel="noreferrer">
            {status.site?.name}
          </a>
          .
        </p>
      )}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        {status.sites.length > 1 && (
          <label className="flex flex-col gap-1 text-sm">
            <span className="font-medium">Jira site</span>
            <select className={select} value={site} onChange={(e) => (setSite(e.target.value), setProject(''), setKind(''))}>
              {status.sites.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Project</span>
          <select className={select} value={project} onChange={(e) => (setProject(e.target.value), setKind(''))}>
            <option value="">Choose…</option>
            {projects.data?.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name} ({p.key})
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          <span className="font-medium">Kind of issue</span>
          <select className={select} value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="">Choose…</option>
            {kinds.data?.map((k) => (
              <option key={k.id} value={k.id}>
                {k.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      {(projects.error ?? kinds.error ?? save.error) && <Alert tone="error">{say(projects.error ?? kinds.error ?? save.error)}</Alert>}
      <div>
        <Button type="submit" disabled={!project || !kind || save.isPending}>
          Save
        </Button>
      </div>
    </form>
  )
}

const FAILED: Record<string, string> = {
  unconfirmed: 'Cloudoptics could not tell whether Jira made the issue. Look for it in the Jira project first.',
  reconnect: 'Cloudoptics can no longer use the Jira sign-in. An admin can connect Jira again in Settings.',
  not_connected: 'Jira was disconnected before the issue was made. An admin can connect Jira again in Settings.',
  site_changed: 'Jira was moved to another site before the issue was made. Try again to create it there.',
  jira_refused: 'Jira refused the issue. An admin can check the project and kind of issue in Settings.',
  rate_limited: 'Jira asked Cloudoptics to slow down. Try again in a few minutes.',
  unavailable: 'Jira could not be reached. Nothing was created. Try again later.',
  not_prepared: 'Cloudoptics could not put this recommendation into an issue. Nothing was sent to Jira. Our team can see why.',
  bad_description: 'Cloudoptics could not write this recommendation in a form Jira accepts. Nothing was sent to Jira.',
  not_found: 'This recommendation is no longer there. Nothing was sent to Jira.',
}

/** A recommendation's Jira issue: its key and link, or the button that asks for it. */
export function JiraIssue({ tenantId, recommendationId, canCreate }: { tenantId: string; recommendationId: string; canCreate: boolean }) {
  const jira = useJira()
  const qc = useQueryClient()
  const status = useStatus(tenantId)
  const key = ['jira-issues', tenantId, recommendationId]
  const links = useQuery({
    queryKey: key,
    queryFn: () => jira.issues(tenantId, recommendationId),
    refetchInterval: (q) => (q.state.data?.items.some((l) => l.status === 'queued' || l.status === 'sending') ? 3000 : false),
  })
  // The button goes away once the issue is asked for, so focus moves to the result line, which
  // then announces "Creating…" and the outcome without moving focus again (WCAG 2.4.3, 4.1.3).
  const result = useRef<HTMLParagraphElement>(null)
  const create = useMutation({
    mutationFn: (checked: boolean) => jira.createIssue(tenantId, recommendationId, checked),
    onSettled: () => void qc.invalidateQueries({ queryKey: key }),
  })
  const link: JiraIssueLink | undefined = links.data?.items.find((l) => l.siteUrl === status.data?.site?.url) ?? links.data?.items[0]
  const ready = status.data?.ready === true
  if (!link && !(canCreate && status.data)) return null
  const creating = create.isPending || link?.status === 'queued' || link?.status === 'sending'
  return (
    <div className="flex flex-wrap items-center gap-3 text-sm">
      <p ref={result} tabIndex={-1} role="status" className="text-secondary">
        {creating ? (
          'Creating the Jira issue…'
        ) : create.error ? (
          <span className="text-critical-ink">{say(create.error)}</span>
        ) : link?.status === 'created' && link.issueUrl ? (
          <a className="text-link underline" href={link.issueUrl} target="_blank" rel="noreferrer">
            Jira issue {link.issueKey}
          </a>
        ) : link?.status === 'failed' ? (
          (FAILED[link.errorCode ?? ''] ?? 'Jira did not take the issue yet. Try again.')
        ) : canCreate && !ready && !link ? (
          'An admin can connect Jira in Settings to create issues.'
        ) : null}
      </p>
      {canCreate && ready && !create.isPending && (!link || link.status === 'failed') && (
        <Button
          variant="secondary"
          onClick={() => {
            result.current?.focus()
            create.mutate(link?.errorCode === 'unconfirmed')
          }}
        >
          {link?.errorCode === 'unconfirmed' ? 'There is no issue in Jira: try again' : link ? 'Try again' : 'Create Jira issue'}
        </Button>
      )}
    </div>
  )
}

function savedSignIn(): { tenantId?: string; state?: string } {
  try {
    return JSON.parse(sessionStorage.getItem(JIRA_SIGN_IN_KEY) ?? '{}') as { tenantId?: string; state?: string }
  } catch {
    return {}
  }
}

/** Where Atlassian sends the browser back: <app URL>/settings/jira/callback (the registered URL).
 *  Finishes only a sign-in this browser started (its state, kept in this tab's session storage). */
export function JiraCallback({ code, state, error }: { code?: string; state?: string; error?: string }) {
  const jira = useJira()
  const qc = useQueryClient()
  const started = useRef(false)
  const [saved] = useState(savedSignIn)
  const tenantId = saved.tenantId
  const refused = error
    ? 'The sign-in was cancelled.'
    : !code || !state || !tenantId || saved.state !== state
      ? 'This sign-in did not start here, or it expired.'
      : null
  const { mutate, isSuccess, error: finishError } = useMutation({
    mutationFn: () => jira.finishConnect(tenantId!, code!, state!),
    onSuccess: (s) => qc.setQueryData(['jira', tenantId], s),
  })
  useEffect(() => {
    // The code never stays in the address bar or the history, and a state is used once.
    window.history.replaceState(null, '', window.location.pathname)
    sessionStorage.removeItem(JIRA_SIGN_IN_KEY)
    if (refused || started.current) return
    started.current = true
    mutate()
  }, [refused, mutate])
  const failed = refused ?? (finishError ? say(finishError) : null)
  return (
    <Card className="flex flex-col gap-3">
      <h1 className="text-lg font-semibold">Connect Jira</h1>
      {!failed && !isSuccess && <p className="text-sm text-secondary">Finishing the sign-in…</p>}
      {failed && <Alert tone="error">{failed} Connect Jira again from Settings.</Alert>}
      {isSuccess && <Alert tone="info">Jira is connected. Choose the project new issues go to.</Alert>}
      <Link to="/settings" search={{ section: 'workspace' }} className="text-link text-sm underline">
        Back to Settings
      </Link>
    </Card>
  )
}
