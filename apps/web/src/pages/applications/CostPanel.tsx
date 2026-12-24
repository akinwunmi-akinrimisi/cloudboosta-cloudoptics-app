import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useEffect, useId, useState } from 'react'

import type { CostLine, GroupDetail } from '../../api/costmap'
import type { Shown } from '../../lib/money'
import { ApiError } from '../../api/types'
import { useApi } from '../../app/context'
import { Alert, Button, Card, cx } from '../../components/ui'
import { useWorkspace } from '../Workspace'
import { appCostsKey, periodText, staleSince, useCostMoney, useMapCosts, useSplitData } from './CostSummary'
import { useApplications } from './GroupList'
import { SplitEditor } from './SplitEditor'
import { OUT_OF_DATE, RULE_LABEL, RULES_VERSION, USAGE_GROUP, kindLabel, ruleText } from './words'

// ADR-023 screen 3, the application's cost (stage 3 Task 10): each resource's cost for this
// application over the period, how a shared one is split (on hover and keyboard focus, WCAG 2.2
// 1.4.13), what could not be split, and the split editor for members and admins. Amounts are
// the server's, in the viewer's currency (each cost at its own days' rates, rounded once).



export interface Volume {
  nodeId: string
  name: string
  allocatedUsd: string
  allocatedShown: Shown
}
export type FoldedLine = CostLine & { volumes: Volume[] }

/**
 * EBS volumes shown once (review of #148): a volume attached to an instance of this application
 * is a child row under the instance, not also a line of its own. Its cost is the volume line's
 * part for this application, so the rows still add up to the application's total. A volume
 * that several applications use keeps its own line, so its rule, "Change split" and
 * out-of-date marker stay visible.
 */
export function foldVolumes(lines: CostLine[]): FoldedLine[] {
  const byId = new Map(lines.map((l) => [l.nodeId, l]))
  const folded = new Set<string>()
  const out = lines.map((l) => {
    const volumes = l.children
      .filter(
        (c) =>
          byId.has(c.nodeId) && c.nodeId !== l.nodeId && !folded.has(c.nodeId) && byId.get(c.nodeId)!.users.length <= 1,
      )
      .map((c) => {
        folded.add(c.nodeId)
        const line = byId.get(c.nodeId)!
        return { nodeId: c.nodeId, name: c.name, allocatedUsd: line.allocatedUsd, allocatedShown: line.allocatedShown }
      })
    return { ...l, volumes }
  })
  return out.filter((l) => !folded.has(l.nodeId))
}

/** "How it's counted": a button whose description opens on hover and on keyboard focus. */
function HowCounted({ line }: { line: CostLine }) {
  const id = useId()
  const [hover, setHover] = useState(false)
  const [focus, setFocus] = useState(false)
  const [dismissed, setDismissed] = useState(false)
  const open = (hover || focus) && !dismissed
  // Escape closes it wherever focus is, also when only the pointer opened it (WCAG 2.2, 1.4.13).
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDismissed(true)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open])
  return (
    <span
      className="relative inline-block"
      onMouseEnter={() => {
        setHover(true)
        setDismissed(false)
      }}
      onMouseLeave={() => setHover(false)}
    >
      <button
        type="button"
        aria-describedby={`${id}-tip`}
        onFocus={() => {
          setFocus(true)
          setDismissed(false)
        }}
        onBlur={() => setFocus(false)}
        className="text-left text-link underline decoration-dotted underline-offset-2"
      >
        {line.rule ? RULE_LABEL[line.rule] : 'Not split yet'}
      </button>
      <span
        id={`${id}-tip`}
        role="tooltip"
        hidden={!open}
        className="absolute top-full right-0 z-10 mt-1 w-64 max-w-[80vw] rounded-sm border border-border-strong bg-surface-1 p-2 text-xs text-primary shadow-card"
      >
        {ruleText(line.rule, line.note)}
      </span>
    </span>
  )
}

export function CostPanel({ tenantId, group: g, canWrite }: { tenantId: string; group: GroupDetail; canWrite: boolean }) {
  const api = useApi()
  const costs = useQuery({
    queryKey: appCostsKey(tenantId, g.id),
    queryFn: () => api.getApplicationCosts(tenantId, g.id),
  })
  const list = useApplications(tenantId)
  const all = useMapCosts(tenantId)
  const split = useSplitData(tenantId)
  const entry = all.data?.find((c) => c.connectionId === g.connectionId)
  const { show } = useCostMoney()
  const { me } = useWorkspace()
  const [editing, setEditing] = useState<string | null>(null)
  const [message, setMessage] = useState('')
  useEffect(() => {
    if (!message) return
    const timer = setTimeout(() => setMessage(''), 8_000)
    return () => clearTimeout(timer)
  }, [message])

  const data = costs.data
  const names = new Map((list.data?.find((c) => c.connectionId === g.connectionId)?.groups ?? []).map((x) => [x.id, x.name]))
  const offered = split.data?.find((s) => s.connectionId === g.connectionId)?.offer ?? false
  const title = `cost-${g.id}`
  return (
    <Card>
      <section aria-labelledby={title} className="flex flex-col gap-3 text-sm">
        <h2 id={title} className="font-medium">
          Cost
        </h2>
        {costs.isLoading && <p className="text-secondary">Loading costs…</p>}
        {costs.error && (
          <p className="text-secondary">
            {costs.error instanceof ApiError && costs.error.status === 404
              ? 'Costs are not available for this group.'
              : "Couldn't load costs. Try again later."}
          </p>
        )}
        {data && !data.period && <p className="text-secondary">Costs appear after your first bill export arrives.</p>}
        {data?.period && (
          <>
            <div>
              <p className="text-2xl font-semibold tabular-nums">{show(data.costShown)}</p>
              <p className="text-secondary">
                {periodText(data.period)}. The Overview shows this month so far, so its figures differ.
              </p>
            </div>
            {entry?.state === 'pending' && <Alert tone="info">Updating costs…</Alert>}
            {staleSince(data.period) && (
              <Alert tone="warning">
                No new bill data since {staleSince(data.period)}. These figures may be out of date.
              </Alert>
            )}
            {entry?.fxMissing && (
              <p className="text-secondary">
                No {me?.currency ?? 'local'} rate for some days; amounts in USD.
              </p>
            )}
            <div aria-live="polite" aria-atomic="true" className="min-h-5 text-secondary">
              {message}
            </div>
            <div className="overflow-x-auto" role="region" aria-label={`Costs of ${g.name}`} tabIndex={0}>
              <table className="w-full text-left text-sm">
                <thead className="text-secondary">
                  <tr>
                    <th scope="col" className="py-2 pr-3 font-medium">Resource</th>
                    <th scope="col" className="py-2 pr-3 font-medium">Type</th>
                    <th scope="col" className="py-2 pr-3 text-right font-medium">Cost (this application)</th>
                    <th scope="col" className="py-2 font-medium">How it&apos;s counted</th>
                  </tr>
                </thead>
                <tbody>
                  {foldVolumes(data.lines).map((l) => (
                    <LineRows
                      key={l.nodeId}
                      line={l}
                      days={data.period!.days}
                      show={show}
                      outOfDate={data.overridesOutOfDate.includes(l.nodeId)}
                      canSplit={canWrite && l.users.length > 1}
                      editing={editing === l.nodeId}
                      onEdit={() => setEditing((e) => (e === l.nodeId ? null : l.nodeId))}
                      editor={
                        <SplitEditor
                          tenantId={tenantId}
                          groupId={g.id}
                          connectionId={g.connectionId}
                          line={l}
                          names={names}
                          onClose={() => setEditing(null)}
                          onSaved={(said) => {
                            setEditing(null)
                            setMessage(said)
                          }}
                        />
                      }
                    />
                  ))}
                </tbody>
              </table>
            </div>
            <p className="text-xs text-muted">rules {RULES_VERSION}</p>
            {data.truncated && <p className="text-secondary">This list shows the first 2,000 resources.</p>}
            {data.couldNotSplit.length > 0 && (
              <div className="flex flex-col gap-1">
                <h3 className="font-medium">Could not split</h3>
                <ul className="flex flex-col gap-1">
                  {data.couldNotSplit.map((t) => (
                    <li key={t}>{t}</li>
                  ))}
                </ul>
                {offered && data.couldNotSplit.some((t) => t.startsWith('Container')) && (
                  <Link to="/applications/split-data" className="text-link underline">
                    How to get container costs per service
                  </Link>
                )}
                {offered && data.couldNotSplit.some((t) => t.includes('NAT') || t.includes('traffic split')) && (
                  <Link to="/applications/split-data" hash="nat-gateways" className="text-link underline">
                    How to get NAT gateway traffic per application
                  </Link>
                )}
              </div>
            )}
          </>
        )}
      </section>
    </Card>
  )
}

function LineRows({
  line: l,
  days,
  show,
  outOfDate,
  canSplit,
  editing,
  onEdit,
  editor,
}: {
  line: FoldedLine
  days: number
  show: (shown: Shown | null | undefined) => string
  outOfDate: boolean
  canSplit: boolean
  editing: boolean
  onEdit: () => void
  editor: React.ReactNode
}) {
  const possible = l.rule === 'excluded_low_confidence'
  const split = !possible && l.rule !== null && l.rule !== 'own'
  const nothing = Number(l.nodeCostUsd) === 0 && l.volumes.length === 0
  return (
    <>
      <tr className="border-t border-border align-top">
        <td className="py-2 pr-3">
          <span className="font-medium break-words">{l.name}</span>
          {l.name !== l.shortId && <span className="block text-xs break-all text-secondary">{l.shortId}</span>}
          {outOfDate && <span className="mt-1 block text-xs text-warning-ink">{OUT_OF_DATE}</span>}
        </td>
        <td className="py-2 pr-3">{kindLabel(l.kind)}</td>
        <td className="py-2 pr-3 text-right">
          {possible ? (
            <span className="text-secondary">Not counted</span>
          ) : nothing ? (
            <span className="text-secondary">No cost in the last {days.toLocaleString()} days</span>
          ) : (
            <>
              <span className="tabular-nums">{show(l.allocatedShown)}</span>
              {split && (
                <span className="block text-xs text-secondary">
                  shared: {show(l.allocatedShown)} of {show(l.nodeCostShown)}
                </span>
              )}
            </>
          )}
        </td>
        <td className="py-2">
          <div className="flex flex-col items-start gap-1">
            <HowCounted line={l} />
            {possible && <span className="text-xs text-secondary">Possible use, not counted</span>}
            {canSplit && (
              <Button
                variant="secondary"
                className={cx('h-8')}
                aria-expanded={editing}
                aria-label={`Change split for ${l.name}`}
                onClick={onEdit}
              >
                Change split
              </Button>
            )}
          </div>
        </td>
      </tr>
      {l.volumes.map((v) => (
        <tr key={v.nodeId} className="align-top">
          <td className="py-1 pr-3 pl-4 text-secondary">
            <span aria-hidden="true">↳ </span>
            <span className="break-all">{v.name}</span>
          </td>
          <td className="py-1 pr-3 text-secondary">{kindLabel('ebs_volume')}</td>
          <td className="py-1 pr-3 text-right text-secondary tabular-nums">
            + {show(v.allocatedShown)} {USAGE_GROUP.storage}
          </td>
          <td className="py-1 text-xs text-secondary">Attached to {l.name}</td>
        </tr>
      ))}
      {editing && (
        <tr>
          <td colSpan={4} className="pb-3">
            {editor}
          </td>
        </tr>
      )}
    </>
  )
}
