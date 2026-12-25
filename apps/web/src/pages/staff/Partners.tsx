import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { useId, useState, type FormEvent } from 'react'

import { ANSWER_MAX_CHARS, type PartnerActionKey, type PartnerAnswer, type PartnerDetail, type PartnerList, type PartnerRow, type PartnerStepKey } from '../../api/partners'
import { useApi } from '../../app/context'
import { Alert, Button, Card, Field } from '../../components/ui'
import { ACTION_LABEL, PARTNERS, STEP_LABEL, duration, verdict, when } from './partnerWords'
import { StaffLayout, staffProblem } from './StaffLayout'
import { STAFF } from './words'

// PRD v2 stage 3c (ADR-034): the design-partner programme, for Cloudoptics staff. Activation, the
// exit gate's "connected AWS within 15 minutes" and actions come from rows the app already keeps;
// each figure shows its row ids. The six answers are recorded here, with who and when.

const KEY = ['staff-partners'] as const
const STEPS = Object.keys(STEP_LABEL) as PartnerStepKey[]
const ACTIONS = Object.keys(ACTION_LABEL) as PartnerActionKey[]
const total = (p: PartnerRow) => ACTIONS.reduce((n, k) => n + p.actions[k].count, 0)

export function Partners() {
  const api = useApi()
  const list = useQuery({ queryKey: KEY, queryFn: () => api.listPartners(), retry: false })
  return (
    <StaffLayout title={PARTNERS.title}>
      <p className="text-sm text-secondary">{PARTNERS.intro}</p>
      {list.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {list.error && <Alert tone="error">{staffProblem(list.error)}</Alert>}
      {list.data && <Gate data={list.data} />}
      {list.data && <Table partners={list.data.partners} />}
      <AddForm />
    </StaffLayout>
  )
}

function Gate({ data }: { data: PartnerList }) {
  const id = useId()
  const g = data.gate
  const counted = g.within + g.later + g.notConnected
  const rows: [string, string | number][] = [
    [PARTNERS.within, g.within],
    [PARTNERS.later, g.later],
    [PARTNERS.notConnected, g.notConnected],
    [PARTNERS.tooSoon, g.tooSoon],
    [PARTNERS.couldntCheck, g.couldntCheck],
    [PARTNERS.median, g.medianSeconds === null ? PARTNERS.nothing : duration(g.medianSeconds)],
  ]
  return (
    <Card>
      <section aria-labelledby={id} className="flex flex-col gap-2 text-sm">
        <h2 id={id} className="font-medium">
          {PARTNERS.gateTitle}
        </h2>
        <p className="text-lg font-semibold">{g.share === null ? PARTNERS.gateNone : PARTNERS.gateShare(g.share, g.within, counted)}</p>
        <p>{PARTNERS.gateTarget(g.threshold, g.met)}</p>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {rows.map(([term, value]) => (
            <div key={term} className="contents">
              <dt className="text-secondary">{term}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
        <p className="text-xs text-secondary">{PARTNERS.measured}</p>
        <p className="text-xs text-secondary">{PARTNERS.active}</p>
        <p className="text-xs text-secondary">{PARTNERS.allSix(data.totals.allSixAnswered, data.totals.partners)}</p>
      </section>
    </Card>
  )
}

function Table({ partners }: { partners: PartnerRow[] }) {
  if (!partners.length) return <p className="text-sm text-secondary">{PARTNERS.none}</p>
  const cols = [PARTNERS.colWorkspace, PARTNERS.colConnect, PARTNERS.colActions, PARTNERS.colLast, PARTNERS.colAnswers]
  return (
    <Card>
      <div className="overflow-x-auto" role="region" aria-label={PARTNERS.title} tabIndex={0}>
        <table aria-label={PARTNERS.title} className="w-full min-w-[40rem] text-left text-sm">
          <thead className="text-secondary">
            <tr>
              {cols.map((c) => (
                <th key={c} scope="col" className="py-2 pr-3 font-medium">
                  {c}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {partners.map((p) => (
              <tr key={p.workspaceId} className="border-t border-border align-top">
                <th scope="row" className="py-2 pr-3 font-normal break-words">
                  <Link to="/staff/partners/$workspaceId" params={{ workspaceId: p.workspaceId }} className="font-medium underline">
                    {p.workspaceName}
                  </Link>
                </th>
                <td className="py-2 pr-3">{verdict(p.connect)}</td>
                <td className="py-2 pr-3">{total(p)}</td>
                <td className="py-2 pr-3">{p.lastAction ? when(p.lastAction.at) : PARTNERS.nothing}</td>
                <td className="py-2">{PARTNERS.answered(p.answered)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  )
}

function AddForm() {
  const api = useApi()
  const qc = useQueryClient()
  const [workspaceId, setWorkspaceId] = useState('')
  const add = useMutation({
    mutationFn: () => api.addPartner(workspaceId.trim()),
    onSuccess: () => {
      setWorkspaceId('')
      void qc.invalidateQueries({ queryKey: KEY })
    },
  })
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (workspaceId.trim()) add.mutate()
  }
  return (
    <Card>
      <form onSubmit={submit} className="flex flex-col gap-3 text-sm">
        <h2 className="font-medium">{PARTNERS.addTitle}</h2>
        <Field label={PARTNERS.workspaceId} value={workspaceId} onChange={(e) => setWorkspaceId(e.target.value)} autoComplete="off" />
        <Button type="submit" className="w-fit" disabled={add.isPending}>
          {PARTNERS.add}
        </Button>
        <p role="status" className="empty:hidden">
          {add.data ? PARTNERS.added(add.data.workspaceName) : ''}
        </p>
        {add.error && <Alert tone="error">{staffProblem(add.error)}</Alert>}
      </form>
    </Card>
  )
}

export function PartnerPage({ workspaceId }: { workspaceId: string }) {
  const api = useApi()
  const one = useQuery({ queryKey: [...KEY, workspaceId], queryFn: () => api.getPartner(workspaceId), retry: false })
  const p = one.data
  return (
    <StaffLayout title={p?.workspaceName ?? PARTNERS.title}>
      <Link to="/staff/partners" className="w-fit text-sm underline">
        {PARTNERS.back}
      </Link>
      {one.isLoading && <p className="text-sm text-secondary">{STAFF.loading}</p>}
      {one.error && <Alert tone="error">{staffProblem(one.error)}</Alert>}
      {p && <Activation p={p} />}
      {p && (
        <Card>
          <section className="flex flex-col gap-3 text-sm">
            <h2 className="font-medium">{PARTNERS.questionsTitle}</h2>
            <p className="text-secondary">{PARTNERS.questionsNote}</p>
            {p.answers.map((a) => (
              <AnswerForm key={a.question} workspaceId={workspaceId} a={a} />
            ))}
          </section>
        </Card>
      )}
      {p && <Remove workspaceId={workspaceId} />}
    </StaffLayout>
  )
}

function Activation({ p }: { p: PartnerDetail }) {
  const c = p.connect
  return (
    <Card>
      <section className="flex flex-col gap-3 text-sm">
        <h2 className="font-medium">{PARTNERS.stepsTitle}</h2>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {STEPS.map((k) => {
            const s = p.steps[k]
            return (
              <div key={k} className="contents">
                <dt className="text-secondary">{STEP_LABEL[k]}</dt>
                <dd>{s ? `${when(s.at)} · ${PARTNERS.funnelRow(s.eventId)}` : PARTNERS.noRecord}</dd>
              </div>
            )
          })}
        </dl>
        <h3 className="font-medium">{PARTNERS.gateTitle}</h3>
        <p>{verdict(c)}</p>
        {c.startedAt && c.startEventId !== null && <p className="text-xs text-secondary">{PARTNERS.start(c.startedAt, c.startEventId)}</p>}
        {c.connectedAt && c.endRunId && <p className="text-xs text-secondary break-all">{PARTNERS.end(c.connectedAt, c.endRunId)}</p>}
        <h3 className="font-medium">{PARTNERS.actionsTitle}</h3>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {ACTIONS.map((k) => (
            <div key={k} className="contents">
              <dt className="text-secondary">{ACTION_LABEL[k]}</dt>
              <dd>
                {p.actions[k].count} <span className="text-xs text-secondary">{PARTNERS.auditRows(p.actions[k].auditIds)}</span>
              </dd>
            </div>
          ))}
        </dl>
        {p.lastAction && <p className="text-xs text-secondary">{PARTNERS.lastAction(p.lastAction.at, p.lastAction.auditId)}</p>}
      </section>
    </Card>
  )
}

function AnswerForm({ workspaceId, a }: { workspaceId: string; a: PartnerAnswer }) {
  const api = useApi()
  const qc = useQueryClient()
  const id = useId()
  const [text, setText] = useState(a.answer ?? '')
  const done = () => void qc.invalidateQueries({ queryKey: KEY })
  const save = useMutation({ mutationFn: () => api.saveAnswer(workspaceId, a.question, text), onSuccess: done })
  const clear = useMutation({
    mutationFn: () => api.clearAnswer(workspaceId, a.question),
    onSuccess: () => {
      setText('')
      done()
    },
  })
  const error = save.error ?? clear.error
  return (
    <div className="flex flex-col gap-1 border-t border-border pt-3">
      <label htmlFor={id} className="font-medium">
        {a.question}. {a.wording}
      </label>
      <textarea
        id={id}
        rows={3}
        maxLength={ANSWER_MAX_CHARS}
        value={text}
        onChange={(e) => setText(e.target.value)}
        className="rounded-sm border border-border-strong bg-surface-1 px-3 py-2"
      />
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="secondary" disabled={save.isPending || !text.trim()} onClick={() => save.mutate()}>
          {PARTNERS.save}
        </Button>
        {a.answer !== null && (
          <Button variant="ghost" disabled={clear.isPending} onClick={() => clear.mutate()}>
            {PARTNERS.clear}
          </Button>
        )}
        <span aria-live="polite" className="text-xs text-secondary">
          {save.isSuccess && !save.isPending ? PARTNERS.saved : ''}
        </span>
      </div>
      {a.recordedAt && <p className="text-xs text-secondary">{PARTNERS.recorded(a.recordedByEmail, a.recordedAt)}</p>}
      {error && <Alert tone="error">{staffProblem(error)}</Alert>}
    </div>
  )
}

function Remove({ workspaceId }: { workspaceId: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [asking, setAsking] = useState(false)
  const remove = useMutation({
    mutationFn: () => api.removePartner(workspaceId),
    onSuccess: async () => {
      qc.removeQueries({ queryKey: [...KEY, workspaceId] })
      await qc.invalidateQueries({ queryKey: KEY })
      await navigate({ to: '/staff/partners' })
    },
  })
  return (
    <div className="flex flex-col gap-2 text-sm">
      {asking ? (
        <>
          <p>{PARTNERS.removeNote}</p>
          <div className="flex gap-2">
            <Button disabled={remove.isPending} onClick={() => remove.mutate()}>
              {PARTNERS.removeConfirm}
            </Button>
            <Button variant="secondary" onClick={() => setAsking(false)}>
              {PARTNERS.cancel}
            </Button>
          </div>
        </>
      ) : (
        <Button variant="secondary" className="w-fit" onClick={() => setAsking(true)}>
          {PARTNERS.remove}
        </Button>
      )}
      {remove.error && <Alert tone="error">{staffProblem(remove.error)}</Alert>}
    </div>
  )
}
