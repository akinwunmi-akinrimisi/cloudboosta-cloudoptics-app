import { useMutation } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'

import type { AnswersInput, Busiest, Downtime, GroupAnswers, Live, Sensitivity, YesNo } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button } from '../../components/ui'
import type { GroupAnswersDeploy } from '../../api/deploy'
import { EXTRA_QUESTIONS, DEPLOY, YES_NO_OPTIONS, groupProblem } from './words'

// ADR-023 screen 4: the four questions per confirmed application (section 4). Each can be left
// unanswered; until all four are given, later stages only suggest changes that are safe without
// them. Editable at any time. A save says which answers it replaces (answeredAt); if someone
// saved since, the server refuses (409) and the form offers Reload.

type Key = 'live' | 'downtime' | 'sensitivity' | 'busiest'

interface Question<V extends string> {
  key: Key
  legend: string
  why: string
  options: [V, string][]
}

const QUESTIONS: [Question<Live>, Question<Downtime>, Question<Sensitivity>, Question<Busiest>] = [
  {
    key: 'live',
    legend: 'Is it live?',
    why: 'Why we ask: we only suggest changes that suit how the application is used.',
    options: [
      ['live', 'Live'],
      ['pre_launch', 'Not launched yet'],
      ['internal', 'Internal only'],
      ['not_used', 'Not used'],
    ],
  },
  {
    key: 'downtime',
    legend: 'How long can it be down?',
    why: 'Why we ask: some changes need a restart. We only suggest them if it can be down that long.',
    options: [
      ['minutes', 'Minutes'],
      ['hours', 'Hours'],
      ['day', 'A day'],
      ['longer', 'Longer'],
    ],
  },
  {
    key: 'sensitivity',
    legend: 'How sensitive is its data?',
    why: 'Why we ask: personal, payment or health data needs more care before anything moves.',
    options: [
      ['public', 'Public'],
      ['internal', 'Internal'],
      ['personal', 'Personal'],
      ['payment_or_health', 'Payment or health'],
    ],
  },
  {
    key: 'busiest',
    legend: 'When is it busiest?',
    why: 'Why we ask: we plan changes and scaling around its busy times.',
    options: [
      ['business_hours', 'Business hours'],
      ['evenings', 'Evenings'],
      ['around_the_clock', 'Around the clock'],
      ['unknown', "Don't know"],
    ],
  },
]

type Values = Record<Key, string | null>
type Extra = 'replaceable' | 'firstRequestDelay'
type ExtraValues = Record<Extra, YesNo | null>

const extraOf = (answers: GroupAnswersDeploy | null): ExtraValues => ({
  replaceable: answers?.replaceable ?? null,
  firstRequestDelay: answers?.firstRequestDelay ?? null,
})

const extraLabel = (value: YesNo | null | undefined) => YES_NO_OPTIONS.find(([v]) => v === value)?.[1] ?? DEPLOY.notAnswered

const browserZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone

function zones(current: string): string[] {
  const all = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : []
  return all.includes(current) ? all : [current, ...all]
}

const valuesOf = (answers: GroupAnswers | null): Values => ({
  live: answers?.live ?? null,
  downtime: answers?.downtime ?? null,
  sensitivity: answers?.sensitivity ?? null,
  busiest: answers?.busiest ?? null,
})

function label(key: Key, value: string | null): string {
  const q = QUESTIONS.find((x) => x.key === key)!
  return (q.options as [string, string][]).find(([v]) => v === value)?.[1] ?? DEPLOY.notAnswered
}

export function FourQuestions({
  tenantId,
  groupId,
  answers,
  canWrite,
  deploy = false,
  onSaved,
  onReload,
}: {
  tenantId: string
  groupId: string
  answers: GroupAnswersDeploy | null
  canWrite: boolean
  /** The workspace has deployment advice: questions 5 and 6 are asked (and sent). */
  deploy?: boolean
  onSaved?: (answers: GroupAnswers) => void
  /** Load the group again (after a 409: someone else saved first). */
  onReload?: () => void
}) {
  const api = useApi()
  const [values, setValues] = useState<Values>(() => valuesOf(answers))
  const [extra, setExtra] = useState<ExtraValues>(() => extraOf(answers))
  const [zone, setZone] = useState(answers?.busiestTz ?? browserZone())
  // The answers this form replaces: what it loaded, then what it saved.
  const [at, setAt] = useState<string | null>(answers?.answeredAt ?? null)
  const loadedAt = answers?.answeredAt ?? null
  const [seen, setSeen] = useState(loadedAt)
  if (loadedAt !== seen) {
    // New answers from the server. Our own save already moved `at`; anything else is someone
    // else's (shown after Reload): show them in place of the form's.
    setSeen(loadedAt)
    if (loadedAt !== at) {
      setAt(loadedAt)
      setValues(valuesOf(answers))
      setExtra(extraOf(answers))
      setZone(answers?.busiestTz ?? browserZone())
    }
  }
  const [message, setMessage] = useState('')
  const options = useMemo(() => zones(zone), [zone])
  const save = useMutation({
    mutationFn: () => {
      const body: AnswersInput = {
        live: values.live as Live | null,
        downtime: values.downtime as Downtime | null,
        sensitivity: values.sensitivity as Sensitivity | null,
        busiest: values.busiest as Busiest | null,
        answeredAt: at,
      }
      if (values.busiest === 'business_hours') body.busiestTz = zone
      if (deploy) {
        body.replaceable = extra.replaceable
        body.firstRequestDelay = extra.firstRequestDelay
      }
      return api.saveAnswers(tenantId, groupId, body)
    },
    onMutate: () => setMessage(''),
    onSuccess: (saved) => {
      setAt(saved.answeredAt)
      setMessage('Saved')
      onSaved?.(saved)
    },
  })

  useEffect(() => {
    if (!message) return
    const timer = setTimeout(() => setMessage(''), 8_000)
    return () => clearTimeout(timer)
  }, [message])

  if (!canWrite) {
    return (
      <ul aria-label="The four questions" className="grid grid-cols-1 gap-3 text-sm sm:grid-cols-2">
        {QUESTIONS.map((q) => (
          <li key={q.key}>
            <span className="font-medium">{q.legend}</span>
            <span className="block">
              {q.key === 'busiest' && answers?.busiest === 'business_hours' && answers.busiestTz
                ? `${label(q.key, answers.busiest)} (${answers.busiestTz})`
                : label(q.key, answers?.[q.key] ?? null)}
            </span>
          </li>
        ))}
        {deploy &&
          EXTRA_QUESTIONS.map((q) => (
            <li key={q.key}>
              <span className="font-medium">{q.legend}</span>
              <span className="block">{extraLabel(answers?.[q.key])}</span>
            </li>
          ))}
      </ul>
    )
  }
  return (
    <form
      className="flex flex-col gap-4 text-sm"
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate()
      }}
    >
      <div data-testid="four-questions-grid" className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        {QUESTIONS.map((q) => (
          <fieldset key={q.key} className="flex min-w-0 flex-col gap-1 rounded-sm border border-border p-3">
            <legend className="px-1 font-medium">{q.legend}</legend>
            <p className="text-xs text-secondary">{q.why}</p>
            {(q.options as [string, string][]).map(([value, text]) => (
              <label key={value} className="inline-flex items-center gap-2">
                <input
                  type="radio"
                  name={`${groupId}-${q.key}`}
                  value={value}
                  checked={values[q.key] === value}
                  onChange={() => setValues((v) => ({ ...v, [q.key]: value }))}
                />
                {text}
              </label>
            ))}
            {q.key === 'busiest' && values.busiest === 'business_hours' && (
              <label className="mt-1 flex flex-col gap-1">
                <span className="font-medium">Time zone</span>
                <select
                  className="h-9 max-w-full rounded-sm border border-border-strong bg-surface-1 px-2 text-primary"
                  value={zone}
                  onChange={(e) => setZone(e.target.value)}
                >
                  {options.map((z) => (
                    <option key={z} value={z}>
                      {z}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </fieldset>
        ))}
      </div>
      {deploy && (
        <div className="flex flex-col gap-2">
          <div data-testid="extra-questions-grid" className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {EXTRA_QUESTIONS.map((q, qi) => (
              <fieldset key={q.key} data-question={q.key} className="flex min-w-0 flex-col gap-1 rounded-sm border border-border p-3">
                <legend className="px-1 font-medium">{q.legend}</legend>
                <p className="text-xs text-secondary">{q.why}</p>
                {YES_NO_OPTIONS.map(([value, text]) => (
                  <label key={value} className="inline-flex items-center gap-2">
                    <input
                      type="radio"
                      name={`${groupId}-${q.key}`}
                      value={value}
                      checked={extra[q.key] === value}
                      onChange={() => setExtra((v) => ({ ...v, [q.key]: value }))}
                    />
                    {text}
                  </label>
                ))}
                {extra[q.key] !== null && (
                  <Button
                    type="button"
                    variant="secondary"
                    className="mt-1 h-8 self-start"
                    aria-label={DEPLOY.clearAnswerFor(qi + 5)}
                    onClick={(e) => {
                      const first = e.currentTarget.closest('fieldset')?.querySelector<HTMLInputElement>('input[type="radio"]')
                      setExtra((v) => ({ ...v, [q.key]: null }))
                      first?.focus()
                    }}
                  >
                    {DEPLOY.clearAnswer}
                  </Button>
                )}
              </fieldset>
            ))}
          </div>
          <p className="text-xs text-secondary">{DEPLOY.moreQuestions}</p>
        </div>
      )}
      {save.error && (
        <Alert tone="error">
          <span>{groupProblem(save.error)}</span>
          {/* A space, not only a margin: the alert is read as one text ("latest.Reload"). */}
          {save.error instanceof ApiError && save.error.status === 409 && onReload && (
            <>
              {' '}
              <Button
                type="button"
                variant="secondary"
                className="ml-2 h-8"
                onClick={() => {
                  save.reset()
                  onReload()
                }}
              >
                Reload
              </Button>
            </>
          )}
        </Alert>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <Button type="submit" disabled={save.isPending}>
          Save answers
        </Button>
        <span aria-live="polite" aria-atomic="true" className="text-secondary">
          {message}
        </span>
      </div>
    </form>
  )
}
