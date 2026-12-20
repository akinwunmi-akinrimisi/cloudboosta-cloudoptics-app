// The money on a diagram (standard S35): one share-out per diagram and currency view.
//
// The server gives the total and its parts exactly: each drawn resource's allocated cost, the
// members not drawn, and what per-line rounding leaves (totalUsd = Σ allocated + notDrawnUsd +
// roundingUsd). Those parts are shared out to whole minor units with `shareOut` (the #149 rule,
// as formatCostParts does), separately in USD and in the local currency, so:
//   - every badge, the not-drawn line, a rounding line and the title total come from one share-out;
//   - a box total is the sum of the displayed badges inside it (in minor units), never rounded
//     on its own; the shared figure likewise;
//   - the title total equals the sum of all displayed parts.
// The rounding part almost always shows 0 and is then left out; when it shows money it is its
// own line, so the displayed parts still add up. A "possible" use has no money and adds nothing.
import { formatCostMoney, shareOut } from '../api/costmap'
import { formatMoney, type CurrencyMode, type FxRate } from '../lib/currency'
import type { Diagram, DiagramNode } from './types'

export interface DiagramAmounts {
  /** Displayed allocated cost per drawn resource; null for a possible use or one not costed. */
  node: Map<string, string | null>
  /** Sum of the displayed resource amounts inside each box (any depth); boxes with none are absent. */
  box: Map<string, string>
  /** Sum of the displayed amounts of shared resources. */
  shared: string
  /** "Other resources in this application (not drawn)". */
  notDrawn: string | null
  /** Shown only when it is not zero in a displayed currency. */
  rounding: string | null
  total: string
}

interface Units {
  currency: string
  approx: boolean
  node: Map<string, number>
  notDrawn: number | null
  rounding: number
  total: number
}

const counted = (n: DiagramNode) => !n.possible && n.allocatedUsd !== null

function unitsIn(d: Diagram, rate: number, currency: string, approx: boolean): Units {
  const nodes = d.nodes.filter(counted)
  const usd = [
    ...nodes.map((n) => Number(n.allocatedUsd)),
    Number(d.notDrawnUsd ?? 0),
    Number(d.roundingUsd ?? 0),
  ]
  const out = shareOut(
    usd.map((u) => u * rate * 100),
    Number(d.totalUsd) * rate * 100,
  )
  return {
    currency,
    approx,
    node: new Map(nodes.map((n, i) => [n.nodeId, out.parts[i]!])),
    notDrawn: d.notDrawnUsd === null ? null : out.parts[nodes.length]!,
    rounding: out.parts[nodes.length + 1]!,
    total: out.total,
  }
}

/** Display amounts for a costed diagram in the viewer's view; null before costing. */
export function diagramAmounts(d: Diagram, fx: FxRate | null, view: CurrencyMode): DiagramAmounts | null {
  if (d.totalUsd === null) return null
  const shown: Units[] = []
  if (view !== 'local' || fx === null) shown.push(unitsIn(d, 1, 'USD', false))
  if (view !== 'usd' && fx !== null) shown.push(unitsIn(d, fx.rate, fx.currency, fx.estimated ?? false))
  const text = (pick: (u: Units) => number) =>
    shown.map((u) => `${u.approx ? '≈' : ''}${formatMoney(pick(u) / 100, u.currency)}`).join(' · ')

  const parentOf = new Map(d.boxes.map((b) => [b.boxId, b.parent]))
  const boxUnits = new Map<string, number[]>()
  for (const n of d.nodes.filter(counted)) {
    for (let at: string | null | undefined = n.boxId; at; at = parentOf.get(at)) {
      const acc = boxUnits.get(at) ?? shown.map(() => 0)
      shown.forEach((u, i) => (acc[i]! += u.node.get(n.nodeId)!))
      boxUnits.set(at, acc)
    }
  }
  const sharedIds = d.nodes.filter((n) => counted(n) && n.shared).map((n) => n.nodeId)
  return {
    node: new Map(d.nodes.map((n) => [n.nodeId, counted(n) ? text((u) => u.node.get(n.nodeId)!) : null])),
    box: new Map([...boxUnits].map(([id, units]) => [id, text((u) => units[shown.indexOf(u)]!)])),
    shared: text((u) => sharedIds.reduce((s, id) => s + u.node.get(id)!, 0)),
    // One rule for the page, the table and the export header: a part is shown only when it
    // shows money in a displayed currency's minor units.
    notDrawn: shown.some((u) => (u.notDrawn ?? 0) !== 0) ? text((u) => u.notDrawn ?? 0) : null,
    rounding: shown.some((u) => u.rounding !== 0) ? text((u) => u.rounding) : null,
    total: text((u) => u.total),
  }
}

/**
 * The badge under a resource: its amount; "shared: {x} of {y}" (y, the whole resource's cost,
 * is context and not part of any sum); "possible" (no money); null before costing.
 */
export function nodeBadge(n: DiagramNode, a: DiagramAmounts | null, fx: FxRate | null, view: CurrencyMode): string | null {
  if (n.possible) return 'possible'
  const x = a?.node.get(n.nodeId)
  if (x == null) return null
  if (n.shared && n.nodeCostUsd !== null) return `shared: ${x} of ${formatCostMoney(n.nodeCostUsd, fx, view)}`
  return x
}

/**
 * The badge as drawn under a resource, one line each: "shared" (also before costing, so a
 * shared resource is never told by its dashed outline alone), then each displayed currency's
 * amount; or "possible". "of {y}" is left to the resource's name, the table and its details:
 * in Both view it did not fit a 128 px resource.
 */
export function nodeBadgeLines(n: DiagramNode, a: DiagramAmounts | null): string[] {
  if (n.possible) return ['possible']
  const x = a?.node.get(n.nodeId)
  const amounts = x == null ? [] : x.split(' · ')
  return n.shared ? ['shared', ...amounts] : amounts
}
