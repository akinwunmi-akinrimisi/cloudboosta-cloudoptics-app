import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useId, useState } from 'react'

import type { CostLine, SplitInput } from '../../api/costmap'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button } from '../../components/ui'
import { appCostsKey, costsKey } from './CostSummary'
import { groupProblem } from './words'

// The split override (ADR-023 section 4, stage 3 Task 10): one percentage per application using
// a shared resource, saved only when they add up to 100.00%. The request sends the version the
// screen was drawn from and each share as a decimal with 5 places; a 409 shows the server's
// words with Reload and is never retried.

/** A part as typed: hundredths of a percent (100.00% is exactly 10,000), or why it can't be read. */
export type Part = { hundredths: number } | { problem: string }

/**
 * Reads a percentage typed with a decimal point or a decimal comma ("33.33", "33,33"). Empty is
 * not 0: it is a part still to fill in. More than 2 decimal places is refused rather than
 * rounded, so what is saved is what the person sees.
 */
export function parsePercent(text: string): Part {
  const t = text.trim()
  const m = /^(\d{1,3})(?:[.,](\d*))?$/.exec(t)
  if (!m) return { problem: 'Enter a percentage from 0 to 100.' }
  const decimals = m[2] ?? ''
  if (decimals.length > 2) return { problem: 'Use at most 2 decimal places.' }
  const hundredths = Number(m[1]) * 100 + Number(decimals.padEnd(2, '0'))
  if (hundredths > 10_000) return { problem: 'Enter a percentage from 0 to 100.' }
  return { hundredths }
}

const fromShare = (share: string | null) => (Number(share ?? 0) * 100).toFixed(2)
const pct = (hundredths: number) => (hundredths / 100).toFixed(2)

export function SplitEditor({
  tenantId,
  groupId,
  connectionId,
  line,
  names,
  onClose,
  onSaved,
}: {
  tenantId: string
  groupId: string
  connectionId: string
  line: CostLine
  names: Map<string, string>
  onClose: () => void
  onSaved: (said: string) => void
}) {
  const api = useApi()
  const qc = useQueryClient()
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(line.users.map((u) => [u.groupId, fromShare(u.share)])),
  )
  const [error, setError] = useState<{ text: string; reload: boolean } | null>(null)
  const id = useId()
  const totalId = `${id}-total`
  const read = line.users.map((u) => parsePercent(values[u.groupId] ?? ''))
  const parts = read.map((r) => ('hundredths' in r ? r.hundredths : NaN))
  const valid = read.every((r) => 'hundredths' in r)
  const total = valid ? parts.reduce((a, b) => a + b, 0) : NaN
  const off = valid && total !== 10_000
  const totalText = !valid
    ? 'Total: —. Fix the parts marked above.'
    : total === 10_000
      ? `Total: ${pct(total)}%`
      : `Total: ${pct(total)}%. Must add up to 100%; ${pct(Math.abs(10_000 - total))}% ${total < 10_000 ? 'left' : 'too much'}.`
  const reload = () => {
    void qc.invalidateQueries({ queryKey: appCostsKey(tenantId, groupId) })
    void qc.invalidateQueries({ queryKey: costsKey(tenantId) })
  }
  const save = useMutation({
    mutationFn: (body: SplitInput) => api.putSplit(tenantId, connectionId, line.nodeId, body),
    onMutate: () => setError(null),
    onSuccess: (_r, body) => {
      reload()
      onSaved(body.mode === 'rule' ? 'Back to the default rule.' : 'Split saved.')
    },
    onError: (e) => setError({ text: groupProblem(e), reload: e instanceof ApiError && e.status === 409 }),
  })
  const name = (id: string) => names.get(id) ?? 'Another application'
  return (
    <fieldset className="mt-1 flex flex-col gap-3 rounded-sm border border-border p-3">
      <legend className="px-1 font-medium">Split {line.name} between applications</legend>
      <p className="text-secondary">
        Give each application a part. The parts must add up to 100%. Your team&apos;s split stays until you change
        it or go back to the default rule.
      </p>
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
                  reload()
                  onClose()
                }}
              >
                Reload
              </Button>
            </>
          )}
        </Alert>
      )}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {line.users.map((u, i) => {
          const r = read[i]!
          const problemId = `${id}-problem-${i}`
          const problem = 'problem' in r ? r.problem : null
          return (
            <div key={u.groupId} className="flex flex-col gap-1">
              <label htmlFor={`${id}-part-${i}`} className="font-medium">
                {name(u.groupId)} (%)
              </label>
              {/* Text, not number: a number input drops a decimal comma and can't say why. */}
              <input
                id={`${id}-part-${i}`}
                type="text"
                inputMode="decimal"
                autoComplete="off"
                value={values[u.groupId] ?? ''}
                aria-invalid={problem !== null || off}
                aria-describedby={problem ? `${problemId} ${totalId}` : totalId}
                onChange={(e) => setValues((v) => ({ ...v, [u.groupId]: e.target.value }))}
                className={`h-9 rounded-sm border bg-surface-1 px-3 text-sm text-primary ${
                  problem ? 'border-critical-ink' : 'border-border-strong'
                }`}
              />
              {problem && (
                <span id={problemId} className="text-sm text-critical-ink">
                  {problem}
                </span>
              )}
            </div>
          )
        })}
      </div>
      <p id={totalId} aria-live="polite" className={total === 10_000 ? 'text-secondary' : 'text-warning-ink'}>
        {totalText}
      </p>
      <div className="flex flex-wrap gap-2">
        <Button
          disabled={save.isPending || total !== 10_000}
          onClick={() =>
            save.mutate({
              version: line.overrideVersion,
              mode: 'custom',
              shares: line.users.map((u, i) => ({ groupId: u.groupId, share: (parts[i]! / 10_000).toFixed(5) })),
            })
          }
        >
          Save split
        </Button>
        {line.rule === 'custom' && (
          <Button
            variant="secondary"
            disabled={save.isPending}
            onClick={() => save.mutate({ version: line.overrideVersion, mode: 'rule' })}
          >
            Use the default rule
          </Button>
        )}
        <Button variant="ghost" onClick={onClose}>
          Cancel
        </Button>
      </div>
    </fieldset>
  )
}
