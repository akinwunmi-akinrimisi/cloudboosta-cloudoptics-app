import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { useEffect, useId, useRef, useState, type FormEvent, type Ref } from 'react'

import { ANSWER_MAX_CHARS, type PartnerActionKey, type PartnerAnswer, type PartnerDetail, type PartnerList, type PartnerRow, type PartnerStepKey } from '../../api/partners'
import { useApi } from '../../app/context'
import { Alert, Button, Card, Field } from '../../components/ui'
import { ACTION_LABEL, PARTNERS, STEP_LABEL, duration, source, verdict, when } from './partnerWords'
import { StaffLayout, staffProblem } from './StaffLayout'
import { STAFF } from './words'

// PRD v2 stage 3c (ADR-034): the design-partner programme, for Cloudoptics staff. Activation, the
// exit gate's "connected AWS within 15 minutes" and actions come from rows the app already keeps;
// each figure shows its row ids. The six answers are recorded here, with who and when. Every
// read is a row in each workspace's audit log, so the pages read once per opening, never again on
// focus or reconnect; saving an answer updates the page from the save's reply. Neither page keeps
// a copy once it closes (gcTime 0), so every opening reads again, whatever the app's staleTime
// (another staff member's edit included).

const KEY = ['staff-partners'] as const
const STEPS = Object.keys(STEP_LABEL) as PartnerStepKey[]
const ACTIONS = Object.keys(ACTION_LABEL) as PartnerActionKey[]
const total = (p: PartnerRow) => ACTIONS.reduce((n, k) => n + p.actions[k].count, 0)

export function Partners() {
  const api = useApi()
  // Each list read writes partner.listed in every partner's audit log: read once per opening,
  // every opening (nothing kept once the page closes), never again while open.
  const list = useQuery({
    queryKey: KEY,
    queryFn: () => api.listPartners(),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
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
  const rows: [string, string | number][] = [
    [PARTNERS.within, g.within],
    [PARTNERS.later, g.later],
    [PARTNERS.notConnected, g.notConnected],
    [PARTNERS.otherCloud, g.otherCloud],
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
        <p className="text-lg font-semibold">
          {g.share === null
            ? PARTNERS.gateNone(g.couldntCheck, g.tooSoon)
            : PARTNERS.gateShare(g.share, g.within, g.counted, g.couldntCheck, g.tooSoon)}
        </p>
        <p>{PARTNERS.gateVerdict(g.threshold, g.verdict)}</p>
        <p>{PARTNERS.gatePartners(data.totals.partners, g.partnerTarget)}</p>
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
      <div className="overflow-x-auto" role="region" aria-label={PARTNERS.tableRegion} tabIndex={0}>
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
        {/* In the page from the start, empty, so the news is announced when it comes. */}
        <p role="status" className={add.data ? undefined : 'sr-only'}>
          {add.data ? PARTNERS.added(add.data.workspaceName) : ''}
        </p>
        {add.error && <Alert tone="error">{staffProblem(add.error)}</Alert>}
      </form>
    </Card>
  )
}

export function PartnerPage({ workspaceId }: { workspaceId: string }) {
  const api = useApi()
  // Read once per opening: every read is a partner.viewed row in the workspace's audit log. Not
  // kept once the page closes (gcTime 0), so the next opening reads again and shows another staff
  // member's edits; not read again while open.
  const one = useQuery({
    queryKey: [...KEY, workspaceId],
    queryFn: () => api.getPartner(workspaceId),
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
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
                <dd>{s ? `${when(s.at)} · ${source('funnel', [s.eventId])}` : PARTNERS.noRecord}</dd>
              </div>
            )
          })}
        </dl>
        <h3 className="font-medium">{PARTNERS.gateTitle}</h3>
        <p>{verdict(c)}</p>
        {c.startedAt && c.startUserId && <p className="text-xs text-secondary break-all">{PARTNERS.start(c.startedAt, c.startUserId)}</p>}
        {c.connectedAt && c.endRunId && <p className="text-xs text-secondary break-all">{PARTNERS.end(c.connectedAt, c.endRunId)}</p>}
        <h3 className="font-medium">{PARTNERS.actionsTitle}</h3>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
          {ACTIONS.map((k) => (
            <div key={k} className="contents">
              <dt className="text-secondary">{ACTION_LABEL[k]}</dt>
              <dd>
                {p.actions[k].count} <span className="text-xs text-secondary">{source('audit', p.actions[k].auditIds)}</span>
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
  const countId = useId()
  const [text, setText] = useState(a.answer ?? '')
  const [seen, setSeen] = useState(a.answer)
  const box = useRef<HTMLTextAreaElement>(null)
  const clearButton = useRef<HTMLButtonElement>(null)
  // "Clear this answer?": focus goes to its Cancel, back to Clear on Cancel, and to the box once
  // the answer is cleared (WCAG 2.4.3).
  const clearing = useConfirm()
  if (a.answer !== seen) {
    // The server's copy changed (another staff member's edit, read on this opening): follow it,
    // unless there is unsaved writing here.
    setSeen(a.answer)
    if (text === (seen ?? '')) setText(a.answer ?? '')
  }
  // Characters as the API counts them (code points); nothing is cut off while typing.
  const length = [...text].length
  const over = length > ANSWER_MAX_CHARS
  const put = (next: PartnerAnswer) => {
    qc.setQueryData<PartnerDetail>([...KEY, workspaceId], (d) => {
      if (!d) return d
      const answers = d.answers.map((x) => (x.question === next.question ? next : x))
      return { ...d, answers, answered: answers.filter((x) => x.answer !== null).length }
    })
    void qc.invalidateQueries({ queryKey: KEY, exact: true })
  }
  const save = useMutation({
    mutationFn: () => api.saveAnswer(workspaceId, a.question, text),
    onSuccess: (saved) => {
      setText(saved.answer ?? '')
      put(saved)
    },
  })
  const clear = useMutation({
    mutationFn: () => api.clearAnswer(workspaceId, a.question),
    onSuccess: () => {
      setText('')
      clearing.close(() => box.current?.focus())
      put({ ...a, answer: null, recordedByEmail: null, recordedAt: null })
    },
  })
  const error = save.error ?? clear.error
  return (
    <div className="flex flex-col gap-1 border-t border-border pt-3">
      <label htmlFor={id} className="font-medium">
        {a.question}. {a.wording}
      </label>
      <textarea
        ref={box}
        id={id}
        rows={3}
        value={text}
        aria-describedby={countId}
        aria-invalid={over || undefined}
        onChange={(e) => setText(e.target.value)}
        className={`rounded-sm border ${over ? 'border-critical-ink' : 'border-border-strong'} bg-surface-1 px-3 py-2`}
      />
      <p id={countId} className={`text-xs ${over ? 'text-critical-ink' : 'text-secondary'}`}>
        {PARTNERS.chars(length, ANSWER_MAX_CHARS)}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="secondary" disabled={save.isPending || over || !text.trim()} onClick={() => save.mutate()}>
          {PARTNERS.save}
        </Button>
        {a.answer !== null && !clearing.open && (
          <Button ref={clearButton} variant="ghost" onClick={clearing.ask}>
            {PARTNERS.clear}
          </Button>
        )}
        {/* In the page from the start, empty, so "Saved." is announced when it comes. */}
        <span role="status" className="text-xs text-secondary">
          {save.isSuccess && !save.isPending ? PARTNERS.saved : ''}
        </span>
      </div>
      {clearing.open && (
        <Confirm
          note={PARTNERS.clearNote}
          confirm={PARTNERS.clearConfirm}
          busy={clear.isPending}
          cancelRef={clearing.cancel}
          onConfirm={() => clear.mutate()}
          onCancel={() => clearing.close(() => clearButton.current?.focus())}
        />
      )}
      {a.recordedAt && <p className="text-xs text-secondary">{PARTNERS.recorded(a.recordedByEmail, a.recordedAt)}</p>}
      {error && <Alert tone="error">{staffProblem(error)}</Alert>}
    </div>
  )
}

/**
 * A question asked in the page ("Clear this answer?"), with focus moved for it (WCAG 2.4.3).
 * ``ask`` opens it and focuses its Cancel (``cancel``, the safe answer); ``close(next)`` closes it
 * and then runs ``next`` (back to the button that opened it, or on to the next place to work),
 * after the page has changed, when that element is there again.
 */
function useConfirm() {
  const [open, setOpen] = useState(false)
  const cancel = useRef<HTMLButtonElement>(null)
  const after = useRef<(() => void) | null>(null)
  useEffect(() => {
    if (open) {
      cancel.current?.focus()
    } else if (after.current) {
      after.current()
      after.current = null
    }
  }, [open])
  const close = (next: () => void) => {
    after.current = next
    setOpen(false)
  }
  return { open, cancel, ask: () => setOpen(true), close }
}

function Confirm({
  note,
  confirm,
  busy,
  cancelRef,
  onConfirm,
  onCancel,
}: {
  note: string
  confirm: string
  busy: boolean
  cancelRef: Ref<HTMLButtonElement>
  onConfirm: () => void
  onCancel: () => void
}) {
  const id = useId()
  return (
    <div role="group" aria-labelledby={id} className="flex flex-col gap-2">
      <p id={id}>{note}</p>
      <div className="flex gap-2">
        <Button disabled={busy} onClick={onConfirm}>
          {confirm}
        </Button>
        <Button ref={cancelRef} variant="secondary" onClick={onCancel}>
          {PARTNERS.cancel}
        </Button>
      </div>
    </div>
  )
}

function Remove({ workspaceId }: { workspaceId: string }) {
  const api = useApi()
  const qc = useQueryClient()
  const navigate = useNavigate()
  const removeButton = useRef<HTMLButtonElement>(null)
  const asking = useConfirm()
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
      {asking.open ? (
        <Confirm
          note={PARTNERS.removeNote}
          confirm={PARTNERS.removeConfirm}
          busy={remove.isPending}
          cancelRef={asking.cancel}
          onConfirm={() => remove.mutate()}
          onCancel={() => asking.close(() => removeButton.current?.focus())}
        />
      ) : (
        <Button ref={removeButton} variant="secondary" className="w-fit" onClick={asking.ask}>
          {PARTNERS.remove}
        </Button>
      )}
      {remove.error && <Alert tone="error">{staffProblem(remove.error)}</Alert>}
    </div>
  )
}
