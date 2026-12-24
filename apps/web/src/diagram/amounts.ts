// The money on a diagram (standard S35), as the server sends it (costmap/diagram_routes.py).
//
// The server converts each cost at the rates of its own days, rounds once and shares the
// drawn resources, the members not drawn and the rounding part out to whole minor units with
// the application's total (the #149 rule; review B1, B2). So:
//   - every badge, the not-drawn line, a rounding line and the title total come from one share-out;
//   - a box total is the sum of the displayed badges inside it, never rounded on its own; the
//     shared figure likewise (both summed by the server);
//   - the title total equals the sum of all displayed parts.
// This module only lays the strings out (lib/money.ts): nothing is multiplied or rounded here.
// The rounding part almost always shows 0 and is then left out; when it shows money it is its
// own line, so the displayed parts still add up. A "possible" use has no money and adds nothing.
import type { Shown } from '../lib/money'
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
  /** Shown only when it is not zero. */
  rounding: string | null
  total: string
}

/** Lays out one amount the server sent ("≈₦150,000.00"; "$2.68 (no NGN rate)"). */
export type ShowFn = (shown: Shown | null | undefined) => string

const counted = (n: DiagramNode) => !n.possible && n.allocatedUsd !== null && n.allocatedShown != null

const zero = (s: Shown | null | undefined) => !s || /^-?0(\.0+)?$/.test(s.amount)

/** Display amounts for a costed diagram; null before costing. */
export function diagramAmounts(d: Diagram, show: ShowFn): DiagramAmounts | null {
  if (d.totalUsd === null || !d.totalShown) return null
  return {
    node: new Map(d.nodes.map((n) => [n.nodeId, counted(n) ? show(n.allocatedShown) : null])),
    box: new Map(Object.entries(d.boxShown ?? {}).map(([id, s]) => [id, show(s)])),
    shared: show(d.sharedShown),
    notDrawn: zero(d.notDrawnShown) ? null : show(d.notDrawnShown),
    rounding: zero(d.roundingShown) ? null : show(d.roundingShown),
    total: show(d.totalShown),
  }
}

/**
 * The badge under a resource: its amount; "shared: {x} of {y}" (y, the whole resource's cost,
 * is context and not part of any sum); "possible" (no money); null before costing.
 */
export function nodeBadge(n: DiagramNode, a: DiagramAmounts | null, show: ShowFn): string | null {
  if (n.possible) return 'possible'
  const x = a?.node.get(n.nodeId)
  if (x == null) return null
  if (n.shared && n.nodeCostShown) return `shared: ${x} of ${show(n.nodeCostShown)}`
  return x
}

/**
 * The badge as drawn under a resource, one line each: "shared" (also before costing, so a
 * shared resource is never told by its dashed outline alone), then the amount; or "possible".
 * "of {y}" is left to the resource's name, the table and its details.
 */
export function nodeBadgeLines(n: DiagramNode, a: DiagramAmounts | null): string[] {
  if (n.possible) return ['possible']
  const x = a?.node.get(n.nodeId)
  const amounts = x == null ? [] : [x]
  return n.shared ? ['shared', ...amounts] : amounts
}
