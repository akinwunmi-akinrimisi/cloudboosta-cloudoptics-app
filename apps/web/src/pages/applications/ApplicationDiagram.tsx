import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { ArrowLeft, Download, Maximize, ZoomIn, ZoomOut } from 'lucide-react'
import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from 'react'

import type { Diagram } from '../../api/costmap'
import { useApi } from '../../app/context'
import { Alert, Button, Card } from '../../components/ui'
import { diagramAmounts, nodeBadge, type DiagramAmounts } from '../../diagram/amounts'
import { CouldntSeePanel } from '../../diagram/CouldntSeePanel'
import { DiagramSvg } from '../../diagram/DiagramSvg'
import { DiagramTable } from '../../diagram/DiagramTable'
import { Legend } from '../../diagram/Legend'
import { DRAW_MAX_NODES, createElk, layoutDiagram, type ElkLike, type LayoutResult } from '../../diagram/layout'
import { kindLabel, linkSentence, nodeNotes, tableLinks, whereText } from '../../diagram/model'
import { useTheme } from '../../diagram/useTheme'
import { formatMoney, type CurrencyMode, type FxRate } from '../../lib/currency'
import { useWorkspace } from '../Workspace'
import { periodText, staleSince, useCostMoney } from './CostSummary'
import { STATUS_LABEL, groupProblem, ruleText } from './words'

// ADR-023 screen 5: one application as a standard AWS diagram with its cost on every resource
// and box, a table view with the same information, and what we couldn't see. The layout runs
// in a Web Worker (the unmodified ELK worker, fetched only here) and is stopped when the page
// closes; above 300 resources, or when the layout fails, the page shows the table and says why.

export type DiagramView = 'diagram' | 'table'
export const diagramKey = (tenantId: string | null, groupId: string) => ['map-application-diagram', tenantId, groupId] as const

const ZOOMS = [0.5, 0.67, 0.8, 1, 1.25, 1.5, 2]

/** Lays the diagram out once per diagram; the worker starts only when ELK is needed. */
function useLayout(d: Diagram | undefined): LayoutResult | null {
  const [result, setResult] = useState<{ for: Diagram; r: LayoutResult } | null>(null)
  useEffect(() => {
    if (!d) return
    let elk: ElkLike | null = null
    const lazy: ElkLike = {
      layout: (g) => (elk ??= createElk()).layout(g),
      terminateWorker: () => elk?.terminateWorker(),
    }
    let live = true
    void layoutDiagram(d, lazy).then((r) => {
      if (live) setResult({ for: d, r })
    })
    return () => {
      live = false
      // S37: the worker never outlives the page (or a newer diagram).
      elk?.terminateWorker()
    }
  }, [d])
  return result && result.for === d ? result.r : null
}

const EXPORT_REASON: Record<'drawing' | 'pending' | 'too_many' | 'timeout' | 'failed', string> = {
  drawing: 'Exports are available once the diagram is drawn.',
  pending: 'Exports are available once costs are updated.',
  too_many: 'Exports need the drawing, and this application has too many resources to draw.',
  timeout: 'Exports need the drawing, and this diagram could not be drawn.',
  failed: 'Exports need the drawing, and this diagram could not be drawn.',
}

type ExportKind = 'svg' | 'png' | 'drawio'
const EXPORTS: { kind: ExportKind; label: string }[] = [
  { kind: 'svg', label: 'SVG' },
  { kind: 'png', label: 'PNG (opens in diagrams.net)' },
  { kind: 'drawio', label: 'draw.io (.drawio)' },
]

function download(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/** SVG, PNG with the diagram inside, and draw.io; disabled, with the reason shown, when not possible. */
function ExportMenu({
  d,
  layout,
  amounts,
  fx,
  view,
}: {
  d: Diagram
  layout: LayoutResult | null
  amounts: DiagramAmounts | null
  fx: FxRate | null
  view: CurrencyMode
}) {
  const id = useId()
  const [busy, setBusy] = useState<ExportKind | null>(null)
  const [failed, setFailed] = useState(false)
  const reason =
    d.costState === 'pending' ? EXPORT_REASON.pending : !layout ? EXPORT_REASON.drawing : layout.ok ? null : EXPORT_REASON[layout.reason]
  const run = async (kind: ExportKind) => {
    if (!layout?.ok) return
    setBusy(kind)
    setFailed(false)
    try {
      const ex = await import('../../diagram/exports')
      const input = { diagram: d, layout: layout.layout, amounts, fx, view, generatedAt: new Date() }
      if (kind === 'svg') download(await ex.exportSvg(input), ex.exportFileName(d.name, 'svg'))
      else if (kind === 'png') download(await ex.exportPng(input), ex.exportFileName(d.name, 'drawio.png'))
      else download(new Blob([ex.exportDrawio(input)], { type: ex.DRAWIO_MIME }), ex.exportFileName(d.name, 'drawio'))
    } catch {
      setFailed(true)
    } finally {
      setBusy(null)
    }
  }
  return (
    <div role="group" aria-labelledby={`${id}-label`} className="flex flex-col gap-1">
      <div className="flex flex-wrap items-center gap-1">
        <span id={`${id}-label`} className="inline-flex items-center gap-1 pr-1 text-sm font-medium">
          <Download size={16} aria-hidden="true" />
          Export
        </span>
        {EXPORTS.map((e) => (
          <Button
            key={e.kind}
            variant="secondary"
            className="h-10"
            disabled={reason !== null || busy !== null}
            aria-describedby={reason ? `${id}-reason` : undefined}
            onClick={() => void run(e.kind)}
          >
            {e.label}
          </Button>
        ))}
      </div>
      {reason && (
        <p id={`${id}-reason`} className="text-sm text-secondary">
          {reason}
        </p>
      )}
      <p role="status" className="text-sm text-secondary">
        {busy ? 'Preparing the export…' : ''}
      </p>
      {failed && <Alert tone="error">We couldn't make the export. Try again; the table has the same information.</Alert>}
    </div>
  )
}

const FALLBACK: Record<'too_many' | 'timeout' | 'failed', (n: number) => string> = {
  too_many: (n) => `This application has ${n.toLocaleString()} resources, too many to draw well. Use the table.`,
  timeout: () => "We couldn't draw this diagram. The table has the same information.",
  failed: () => "We couldn't draw this diagram. The table has the same information.",
}

export function ApplicationDiagram({ groupId, view }: { groupId: string; view: DiagramView }) {
  const api = useApi()
  const { tenantId } = useWorkspace()
  const diagram = useQuery({
    queryKey: diagramKey(tenantId, groupId),
    queryFn: () => api.getApplicationDiagram(tenantId as string, groupId),
    enabled: tenantId !== null,
  })
  if (tenantId === null) return null
  return (
    <div className="flex flex-col gap-6">
      <Link to="/applications/$groupId" params={{ groupId }} className="inline-flex items-center gap-1 text-sm text-link underline">
        <ArrowLeft size={16} aria-hidden="true" /> Back to {diagram.data?.name ?? 'the application'}
      </Link>
      {diagram.isLoading && <p className="text-sm text-secondary">Loading…</p>}
      {diagram.error && <Alert tone="error">{groupProblem(diagram.error)}</Alert>}
      {diagram.data && <Page d={diagram.data} groupId={groupId} view={view} />}
    </div>
  )
}

function Page({ d, groupId, view }: { d: Diagram; groupId: string; view: DiagramView }) {
  const navigate = useNavigate()
  const theme = useTheme()
  const { view: currency, rate, money } = useCostMoney(d.fx)
  const amounts = useMemo(() => diagramAmounts(d, rate, currency), [d, rate, currency])
  const layout = useLayout(d)
  const [zoom, setZoom] = useState(ZOOMS.indexOf(1))
  const [open, setOpen] = useState<string | null>(null)
  const opener = useRef<Element | null>(null)
  const fallback = layout && !layout.ok ? FALLBACK[layout.reason](d.nodes.length) : null
  const showTable = view === 'table' || fallback !== null
  const stale = d.period ? staleSince(d.period) : null
  const radio = useId()

  const openNode = (nodeId: string) => {
    opener.current = document.activeElement
    setOpen(nodeId)
  }
  const close = () => {
    setOpen(null)
    const el = opener.current
    opener.current = null
    // Return focus to the resource the detail was opened from (WCAG 2.4.3).
    queueMicrotask(() => (el as HTMLElement | SVGElement | null)?.focus())
  }

  return (
    <>
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-2xl font-semibold break-words">{d.name}</h1>
          <span className="rounded-full bg-surface-2 px-2.5 py-0.5 text-xs font-medium text-secondary">{STATUS_LABEL[d.status]}</span>
        </div>
        {d.period && (
          <p className="text-sm text-secondary">
            {periodText(d.period)}. The Overview shows this month so far, so its figures differ.
          </p>
        )}
        {d.costState === 'pending' && <Alert tone="info">Updating costs… usually a few minutes</Alert>}
        {d.costState === 'no_bills' && <p className="text-sm text-secondary">Costs appear after your first bill export arrives.</p>}
        {d.costState === 'none' && <p className="text-sm text-secondary">No costs yet for this application.</p>}
        {d.costState === 'ready' && stale && (
          <Alert tone="warning">No new bill data since {stale}. These figures may be out of date.</Alert>
        )}
        {amounts && (
          <p className="text-lg font-medium tabular-nums">
            Total {amounts.total}, of which shared {amounts.shared}
          </p>
        )}
        {amounts?.notDrawn && (
          <p className="text-sm text-secondary">Other resources in this application (not drawn): {amounts.notDrawn}</p>
        )}
        {amounts?.rounding && <p className="text-sm text-secondary">Rounding: {amounts.rounding}</p>}
        {amounts && d.notTiedUsd !== null && (
          <p className="text-sm text-secondary">
            Data transfer not tied to a resource across this account: {money(d.notTiedUsd)} (not in this total)
          </p>
        )}
        {amounts &&
          (d.fxMissing ? (
            <p className="text-sm text-secondary">No local-currency rate for some days; amounts in USD.</p>
          ) : (
            rate &&
            currency !== 'usd' && (
              <p className="text-sm text-secondary">
                Billed in USD; converted at about {rate.estimated ? '≈' : ''}
                {formatMoney(rate.rate, rate.currency)} per $ (average of daily rates).
              </p>
            )
          ))}
        {d.truncated && <p className="text-sm text-secondary">This diagram shows the first 2,000 resources.</p>}
      </div>

      <Card>
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <fieldset className="flex items-center gap-1 text-sm">
              <legend className="sr-only">Show as</legend>
              {(['diagram', 'table'] as const).map((v) => (
                <label
                  key={v}
                  className="inline-flex min-h-10 cursor-pointer items-center gap-2 rounded-sm border border-border-strong px-3 has-[:checked]:bg-surface-2 has-[:checked]:font-medium"
                >
                  <input
                    type="radio"
                    name={radio}
                    value={v}
                    checked={view === v}
                    onChange={() => void navigate({ to: '/applications/$groupId/diagram', params: { groupId }, search: v === 'table' ? { view: 'table' } : {} })}
                  />
                  {v === 'diagram' ? 'Diagram' : 'Table'}
                </label>
              ))}
            </fieldset>
            {!showTable && layout?.ok && (
              <div role="group" aria-label="Zoom" className="flex items-center gap-1">
                <Button variant="secondary" className="h-10" aria-label="Zoom out" onClick={() => setZoom((z) => Math.max(0, z - 1))}>
                  <ZoomOut size={16} aria-hidden="true" />
                </Button>
                <Button variant="secondary" className="h-10" aria-label="Zoom in" onClick={() => setZoom((z) => Math.min(ZOOMS.length - 1, z + 1))}>
                  <ZoomIn size={16} aria-hidden="true" />
                </Button>
                <Button variant="secondary" className="h-10" aria-label="Actual size" onClick={() => setZoom(ZOOMS.indexOf(1))}>
                  <Maximize size={16} aria-hidden="true" />
                </Button>
              </div>
            )}
          </div>

          <ExportMenu d={d} layout={layout} amounts={amounts} fx={rate} view={currency} />
          {fallback && <Alert tone="info">{fallback}</Alert>}
          {showTable ? (
            <DiagramTable diagram={d} amounts={amounts} fx={rate} view={currency} />
          ) : !layout ? (
            <p className="text-sm text-secondary" role="status">
              Drawing the diagram…
            </p>
          ) : (
            layout.ok && (
              // The drawing may scroll both ways at any width (WCAG 1.4.10 exempts diagrams); the
              // focused resource is scrolled into view. No drag is needed (2.5.7).
              <div role="region" aria-label={`Diagram of ${d.name}`} className="max-h-[70vh] overflow-auto rounded-sm border border-border">
                <DiagramSvg
                  diagram={d}
                  layout={layout.layout}
                  amounts={amounts}
                  fx={rate}
                  view={currency}
                  theme={theme}
                  mode="screen"
                  scale={ZOOMS[zoom]}
                  onOpenNode={openNode}
                />
              </div>
            )
          )}
          {open && <NodeDetail d={d} nodeId={open} amounts={amounts} onClose={close} />}
        </div>
      </Card>

      <Card>
        <Legend icons={d.icons} snapshotAt={d.snapshotAt} />
      </Card>

      <CouldntSeePanel lines={d.couldntSee} label={d.name} money={money} />
    </>
  )
}

function NodeDetail({
  d,
  nodeId,
  amounts,
  onClose,
}: {
  d: Diagram
  nodeId: string
  amounts: ReturnType<typeof diagramAmounts>
  onClose: () => void
}) {
  const { view, rate } = useCostMoney(d.fx)
  const n = d.nodes.find((x) => x.nodeId === nodeId)
  const heading = useId()
  const closeRef = useRef<HTMLButtonElement>(null)
  useEffect(() => closeRef.current?.focus(), [nodeId])
  if (!n) return null
  const links = tableLinks(d).filter((e) => e.src === nodeId || e.dst === nodeId)
  const cost = nodeBadge(n, amounts, rate, view)
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.preventDefault()
      onClose()
    }
  }
  const row = (term: string, value: React.ReactNode) => (
    <div className="grid grid-cols-1 gap-x-3 sm:grid-cols-[12rem_1fr]">
      <dt className="font-medium">{term}</dt>
      <dd className="break-words">{value}</dd>
    </div>
  )
  return (
    <div role="dialog" aria-labelledby={heading} onKeyDown={onKeyDown} className="rounded-sm border border-border-strong bg-surface-2 p-4 text-sm">
      <div className="flex items-start justify-between gap-3">
        <h2 id={heading} className="font-medium break-words">
          {n.label}
        </h2>
        <Button ref={closeRef} variant="secondary" className="h-8" onClick={onClose}>
          Close
        </Button>
      </div>
      <dl className="mt-2 flex flex-col gap-1">
        {row('Type', kindLabel(n.kind))}
        {row('Where', whereText(d, n))}
        {cost && row('Cost for this application', n.possible ? 'Possible use, not counted' : cost)}
        {(n.rule || n.possible) && row("How it's counted", n.possible ? ruleText('excluded_low_confidence', null) : ruleText(n.rule, n.note))}
        {nodeNotes(n).length > 0 && row('Notes', nodeNotes(n).join(' '))}
        {row(
          'Links',
          links.length === 0 ? (
            'None drawn'
          ) : (
            <ul className="flex flex-col gap-0.5">
              {links.map((e) => (
                <li key={e.id}>{linkSentence(d, e, nodeId)}</li>
              ))}
            </ul>
          ),
        )}
      </dl>
    </div>
  )
}

export { DRAW_MAX_NODES }
