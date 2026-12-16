import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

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

/** Hundredths of a percent, so 100.00% is exactly 10,000 and shares are exact 5-place decimals. */
const toHundredths = (percent: string) => Math.round(Number(percent) * 100)
const fromShare = (share: string | null) => (Number(share ?? 0) * 100).toFixed(2)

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
  const parts = line.users.map((u) => toHundredths(values[u.groupId] ?? '0'))
  const valid = parts.every((p) => Number.isFinite(p) && p >= 0 && p <= 10_000)
  const total = valid ? parts.reduce((a, b) => a + b, 0) : NaN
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
          {error.reload && (
            <Button
              variant="secondary"
              className="ml-3 h-8"
              onClick={() => {
                setError(null)
                reload()
                onClose()
              }}
            >
              Reload
            </Button>
          )}
        </Alert>
      )}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        {line.users.map((u) => (
          <label key={u.groupId} className="flex flex-col gap-1">
            <span className="font-medium">{name(u.groupId)} (%)</span>
            <input
              type="number"
              inputMode="decimal"
              min={0}
              max={100}
              step={0.01}
              value={values[u.groupId] ?? ''}
              onChange={(e) => setValues((v) => ({ ...v, [u.groupId]: e.target.value }))}
              className="h-9 rounded-sm border border-border-strong bg-surface-1 px-3 text-sm text-primary"
            />
          </label>
        ))}
      </div>
      <p aria-live="polite" className={total === 10_000 ? 'text-secondary' : 'text-warning-ink'}>
        Total: {Number.isFinite(total) ? (total / 100).toFixed(2) : '—'}%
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
        {line.overrideVersion > 0 && (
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
