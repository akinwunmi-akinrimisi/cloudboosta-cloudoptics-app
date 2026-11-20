import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  CircleCheck,
  CircleDashed,
  CircleX,
  Cloud,
  ListChecks,
  LogIn,
  MousePointerClick,
  ShieldCheck,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import type {
  AzureSignInApplied,
  AzureSignInPlan,
  AzureSignInScopes,
  AzureStepResult,
  AzurePlanStep,
} from '../../api/types'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { CopyRow, Disclosure, NewTab, Todo, TodoItem } from '../../components/onboarding'
import { Alert } from '../../components/ui'

// "Connect Azure" (ADR-020): sign in with Microsoft and approve, pick the subscription, see
// exactly what will be made, Create, watch each call, then Check access. The browser only ever
// holds a random session handle; the Microsoft token stays on the server, encrypted, for 15
// minutes at most, and is dropped when Create runs.

/** Where the callback page finds the workspace a sign-in was started from. */
export const AZURE_SIGN_IN_KEY = 'cloudoptics.azure-sign-in'

/** The browser leaves for Microsoft (the demo: straight to the callback page). Tests swap it. */
export const azureBrowser = {
  go: (url: string): void => {
    window.location.assign(url)
  },
}

/** What Microsoft sends back to the callback page. */
export interface AzureSignInReturn {
  code?: string
  state?: string
  error?: string
}

function message(err: unknown): string {
  return err instanceof ApiError ? err.message : 'Something went wrong. Try again.'
}

export const SIGN_IN_FLOW = {
  from: { icon: Cloud, label: 'Your Azure' },
  link: { icon: ShieldCheck, label: 'One sign-in' },
}

/** Whether "Connect Azure" is set up here; false while unknown or on error. */
export function useAzureSignIn(tenantId: string) {
  const api = useApi()
  const q = useQuery({
    queryKey: ['azure-signin', tenantId],
    queryFn: () => api.azureSignIn(tenantId),
    staleTime: 5 * 60_000,
    retry: false,
  })
  return { ready: !q.isPending, enabled: q.data?.enabled === true, deployUrl: q.data?.deployUrl ?? null }
}

function useStart(tenantId: string) {
  const api = useApi()
  return useMutation({
    mutationFn: () => api.startAzureSignIn(tenantId),
    onSuccess: ({ authorizeUrl }) => {
      sessionStorage.setItem(AZURE_SIGN_IN_KEY, tenantId)
      azureBrowser.go(authorizeUrl)
    },
  })
}

/** The button that opens Microsoft's sign-in. */
export function ConnectAzureButton({ tenantId, label = 'Connect Azure' }: { tenantId: string; label?: string }) {
  const start = useStart(tenantId)
  return (
    <>
      {start.error && <Alert tone="error">{message(start.error)}</Alert>}
      <button
        type="button"
        className="ed-btn wide"
        disabled={start.isPending || start.isSuccess}
        onClick={() => start.mutate()}
      >
        {start.isPending || start.isSuccess ? 'Opening Microsoft…' : label}
      </button>
    </>
  )
}

/** The three steps with the main button, on the connect page. */
export function AzureSignInSteps({ tenantId }: { tenantId: string }) {
  return (
    <Todo label="Connect Azure in three steps">
      <TodoItem n={1} icon={MousePointerClick} title="Press the button" hint="Microsoft opens" go>
        <ConnectAzureButton tenantId={tenantId} />
      </TodoItem>
      <TodoItem n={2} icon={LogIn} title="Sign in, approve" hint="Owner of the subscription" />
      <TodoItem n={3} icon={ListChecks} title="Pick it, check the list, Create" hint="Cloudoptics does the rest" />
    </Todo>
  )
}

const MARK: Record<AzureStepResult['status'], [typeof CircleCheck, string, string]> = {
  pending: [CircleDashed, 'skip', 'To do'],
  running: [CircleDashed, 'warn', 'Working…'],
  done: [CircleCheck, 'ok', 'Done'],
  failed: [CircleX, 'bad', 'Failed'],
}

/** The plan, or each call as it runs: one ledger line per step. */
export function StepList({ steps, label }: { steps: (AzurePlanStep | AzureStepResult)[]; label: string }) {
  return (
    <ul className="ed-checks" aria-label={label}>
      {steps.map((s, i) => {
        const status = 'status' in s ? s.status : null
        const [Icon, tone, words] = status ? MARK[status] : [CircleDashed, 'skip', '']
        return (
          <li key={`${s.id}-${i}`}>
            <Icon size={20} className={`mk ${tone}`} aria-hidden="true" />
            <div className="txt">
              <b>{s.label}</b>
              <p className="font-mono text-xs break-all">{s.target}</p>
              {'result' in s && s.result && <p>{s.result}</p>}
            </div>
            {status && <span className="pill text-sm">{words}</span>}
          </li>
        )
      })}
    </ul>
  )
}

/** For an admin who will do it instead: the template and our object ID. */
function SendToAdmin({ deployUrl, principalId }: { deployUrl: string; principalId: string | null }) {
  return (
    <Disclosure summary="Send this to your admin" className="mt-6">
      <p className="text-sm text-secondary">
        An Owner opens Deploy to Azure and pastes the Cloudoptics object ID. It makes the same things.
      </p>
      <div className="mt-3 flex flex-col gap-3">
        <div>
          <NewTab href={deployUrl} className="ed-btn ghost">
            Deploy to Azure
          </NewTab>
        </div>
        {principalId && (
          <div className="ed-kv">
            <CopyRow label="Cloudoptics object ID" value={principalId} />
          </div>
        )}
      </div>
    </Disclosure>
  )
}

type Stage =
  | { kind: 'finishing' }
  | { kind: 'error'; message: string }
  | { kind: 'pick'; scopes: AzureSignInScopes }
  | { kind: 'plan'; scopes: AzureSignInScopes; plan: AzureSignInPlan }
  | { kind: 'applying'; scopes: AzureSignInScopes; plan: AzureSignInPlan; steps: AzureStepResult[] }
  | { kind: 'done'; plan: AzureSignInPlan; result: AzureSignInApplied }

/** Microsoft sent the browser back: finish the sign-in, then pick, plan, Create, Check access. */
export function AzureSignInFlow({
  tenantId,
  back,
  onConnected,
}: {
  tenantId: string
  back: AzureSignInReturn
  onConnected: (connectionId: string) => void
}) {
  const api = useApi()
  const qc = useQueryClient()
  const sent = useRef(false)
  const cancelled = back.error === 'access_denied' || back.error === 'consent_required'
  const [stage, setStage] = useState<Stage>(() =>
    back.error
      ? {
          kind: 'error',
          message: cancelled
            ? 'Not approved in Microsoft. Nothing was changed in Azure.'
            : 'Microsoft did not finish the sign-in. Nothing was changed in Azure.',
        }
      : !back.code || !back.state
        ? { kind: 'error', message: 'Microsoft did not send the sign-in back.' }
        : { kind: 'finishing' },
  )
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const [scopeType, setScopeType] = useState<'subscription' | 'billing_account'>('subscription')
  const [subscriptionId, setSubscriptionId] = useState('')
  const [billingAccountId, setBillingAccountId] = useState('')
  const { deployUrl } = useAzureSignIn(tenantId)
  const heading = useRef<HTMLHeadingElement>(null)
  useEffect(() => heading.current?.focus(), [stage.kind])

  useEffect(() => {
    // The state works once: never send it twice (a re-render, React's strict mode).
    if (sent.current || stage.kind !== 'finishing' || !back.code || !back.state) return
    sent.current = true
    api
      .finishAzureSignIn(tenantId, back.code, back.state)
      .then((scopes) => {
        sessionStorage.removeItem(AZURE_SIGN_IN_KEY)
        setSubscriptionId(scopes.subscriptions[0]?.id ?? '')
        setStage({ kind: 'pick', scopes })
      })
      .catch((err: unknown) => setStage({ kind: 'error', message: message(err) }))
  }, [api, back, stage.kind, tenantId])

  const plan = async (scopes: AzureSignInScopes) => {
    setBusy(true)
    setProblem(null)
    try {
      const made = await api.planAzureSignIn(tenantId, scopes.session, {
        scopeType,
        subscriptionId,
        billingAccountId: scopeType === 'billing_account' ? billingAccountId : null,
      })
      setStage({ kind: 'plan', scopes, plan: made })
    } catch (err) {
      setProblem(message(err))
    } finally {
      setBusy(false)
    }
  }

  const create = async (scopes: AzureSignInScopes, made: AzureSignInPlan) => {
    const pending: AzureStepResult[] = made.steps.map((s) => ({ ...s, status: 'pending', result: null, at: null }))
    setStage({ kind: 'applying', scopes, plan: made, steps: pending })
    let finished = false
    const poll = async () => {
      while (!finished) {
        await new Promise((r) => setTimeout(r, 700))
        if (finished) return
        try {
          const { steps } = await api.azureSignInProgress(tenantId, scopes.session)
          if (!finished && steps.length) setStage({ kind: 'applying', scopes, plan: made, steps })
        } catch {
          // The final answer comes from Create itself.
        }
      }
    }
    void poll()
    try {
      const result = await api.applyAzureSignIn(tenantId, scopes.session)
      finished = true
      if (result.connection) void qc.invalidateQueries({ queryKey: ['connections'] })
      setStage({ kind: 'done', plan: made, result })
    } catch (err) {
      finished = true
      setStage({ kind: 'error', message: message(err) })
    }
  }

  const check = async (connectionId: string) => {
    setBusy(true)
    setProblem(null)
    try {
      await api.validateAzureConnection(tenantId, connectionId)
      onConnected(connectionId)
    } catch (err) {
      setProblem(message(err))
    } finally {
      setBusy(false)
    }
  }

  if (stage.kind === 'finishing') {
    return (
      <section className="max-w-[760px]">
        <h1 ref={heading} tabIndex={-1} className="ed-h1">
          Signing in
        </h1>
        <div className="ed-wait" role="status">
          <span className="dot" aria-hidden="true" />
          <p>Reading what you can connect…</p>
        </div>
      </section>
    )
  }

  if (stage.kind === 'error') {
    return (
      <section className="max-w-[760px]">
        <h1 ref={heading} tabIndex={-1} className="ed-h1">
          Connect Azure
        </h1>
        <div className="my-6">
          <Alert tone="error">{stage.message}</Alert>
        </div>
        <AzureSignInSteps tenantId={tenantId} />
      </section>
    )
  }

  if (stage.kind === 'pick') {
    const { scopes } = stage
    const billing = scopes.billingAccounts.filter((b) => b.supported)
    return (
      <section className="max-w-[760px]">
        <h1 ref={heading} tabIndex={-1} className="ed-h1">
          What to connect
        </h1>
        <p className="ed-sub break-all">Directory {scopes.directoryId}</p>
        <form
          className="ed-sheet ed-form mt-7"
          onSubmit={(e) => {
            e.preventDefault()
            void plan(scopes)
          }}
        >
          {billing.length > 0 && (
            <fieldset className="min-w-0">
              <legend className="mb-2 text-sm font-medium text-primary">Connect</legend>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {(
                  [
                    ['subscription', 'A subscription', 'Its own costs'],
                    ['billing_account', 'A billing account', 'Everything it bills'],
                  ] as const
                ).map(([id, label, hint]) => (
                  <label key={id} className="ed-tile">
                    <input
                      type="radio"
                      name="azure-scope"
                      checked={scopeType === id}
                      onChange={() => {
                        setScopeType(id)
                        if (id === 'billing_account' && !billingAccountId) setBillingAccountId(billing[0]?.id ?? '')
                      }}
                    />
                    <span className="min-w-0">
                      <b>{label}</b>
                      <small>{hint}</small>
                    </span>
                  </label>
                ))}
              </div>
            </fieldset>
          )}
          {scopeType === 'billing_account' && (
            <div className="flex flex-col gap-1">
              <label htmlFor="azure-billing" className="text-sm font-medium">
                Billing account
              </label>
              <select
                id="azure-billing"
                className="h-11 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
                value={billingAccountId}
                onChange={(e) => setBillingAccountId(e.target.value)}
              >
                {billing.map((b) => (
                  <option key={b.id} value={b.id}>
                    {b.name}
                  </option>
                ))}
              </select>
            </div>
          )}
          <div className="flex flex-col gap-1">
            <label htmlFor="azure-subscription" className="text-sm font-medium">
              {scopeType === 'billing_account' ? 'Subscription for the export storage' : 'Subscription'}
            </label>
            <select
              id="azure-subscription"
              className="h-11 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm"
              value={subscriptionId}
              onChange={(e) => setSubscriptionId(e.target.value)}
            >
              {scopes.subscriptions.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name} ({s.id})
                </option>
              ))}
            </select>
          </div>
          {problem && <Alert tone="error">{problem}</Alert>}
          <button type="submit" className="ed-btn wide" disabled={busy || !subscriptionId}>
            {busy ? 'Checking…' : 'Continue'}
          </button>
        </form>
      </section>
    )
  }

  if (stage.kind === 'plan') {
    const { scopes, plan: made } = stage
    return (
      <section className="max-w-[760px]">
        <h1 ref={heading} tabIndex={-1} className="ed-h1">
          We&apos;ll create
        </h1>
        <p className="ed-sub break-all">
          In {made.scope}, region {made.location}. All read-only for Cloudoptics.
        </p>
        <StepList steps={made.steps} label="What Create makes" />
        <p className="mt-4 text-sm text-secondary">{made.needs}</p>
        {problem && (
          <div className="mt-4">
            <Alert tone="error">{problem}</Alert>
          </div>
        )}
        <div className="ed-actions end">
          <button type="button" className="ed-btn ghost" onClick={() => setStage({ kind: 'pick', scopes })}>
            Back
          </button>
          <button type="button" className="ed-btn" onClick={() => void create(scopes, made)}>
            Create
          </button>
        </div>
        <SendToAdmin deployUrl={made.deployUrl} principalId={made.principalId} />
      </section>
    )
  }

  if (stage.kind === 'applying') {
    return (
      <section className="max-w-[760px]">
        <h1 ref={heading} tabIndex={-1} className="ed-h1">
          Creating
        </h1>
        <p role="status" className="ed-sub">
          {stage.steps.filter((s) => s.status === 'done').length} of {stage.steps.length} done
        </p>
        <StepList steps={stage.steps} label="Progress" />
      </section>
    )
  }

  const { result, plan: made } = stage
  const ok = result.status === 'done' && result.connection
  return (
    <section className="max-w-[760px]">
      <h1 ref={heading} tabIndex={-1} className="ed-h1">
        {ok ? 'Created' : 'Not finished'}
      </h1>
      <p role="status" className="ed-sub">
        {ok ? 'Your sign-in is no longer kept. Next: check access.' : 'Nothing is made twice when you try again.'}
      </p>
      {!ok && result.message && (
        <div className="my-6">
          <Alert tone="error">{result.message}</Alert>
        </div>
      )}
      <StepList steps={result.steps} label="What Cloudoptics did" />
      {problem && (
        <div className="mt-4">
          <Alert tone="error">{problem}</Alert>
        </div>
      )}
      <div className="ed-actions end">
        {ok && result.connection ? (
          <button
            type="button"
            className="ed-btn"
            disabled={busy}
            onClick={() => void check(result.connection?.id ?? '')}
          >
            {busy ? 'Checking access…' : 'Check access'}
          </button>
        ) : (
          <div className="w-full max-w-sm">
            <ConnectAzureButton tenantId={tenantId} label="Sign in and try again" />
          </div>
        )}
      </div>
      {!ok && <SendToAdmin deployUrl={deployUrl ?? made.deployUrl} principalId={made.principalId} />}
    </section>
  )
}
