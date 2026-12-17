// The ELK JSON graph for a diagram (ADR-023 §7 "Rendering approach"). Pure and deterministic:
// the same diagram, in any order, gives the same graph, so ELK (same version, randomSeed 1)
// gives the same drawing, on screen and in every export.
import type { Diagram, DiagramEdge } from './types'

/** A resource: 48 px icon, a two-line label and a cost badge. */
/** A resource: its 48 px icon, two label lines, then up to three badge lines ("shared", USD, local). */
export const NODE = { width: 128, height: 132, icon: 48 } as const
/** A box: a label row with its 32 px group icon on top. */
export const BOX_PADDING = '[top=44,left=16,bottom=16,right=16]'
export const BOX_ICON_SIZE = 32
/** An empty box (the Internet) is drawn at a resource's size. */
export const EMPTY_BOX = { width: NODE.width, height: 80 } as const

export const LAYOUT_OPTIONS: Record<string, string> = {
  'elk.algorithm': 'layered',
  'elk.hierarchyHandling': 'INCLUDE_CHILDREN',
  'elk.edgeRouting': 'ORTHOGONAL',
  'elk.direction': 'RIGHT',
  'elk.randomSeed': '1',
  'elk.spacing.nodeNode': '24',
  'elk.layered.spacing.nodeNodeBetweenLayers': '48',
}

/** The ELK JSON subset we send (https://eclipse.dev/elk/documentation/tooldevelopers/graphdatastructure/jsonformat.html). */
export interface ElkInput {
  id: string
  width?: number
  height?: number
  layoutOptions?: Record<string, string>
  /** Present (maybe empty) on boxes, absent on resources. */
  children?: ElkInput[]
}

export interface ElkEdgeInput {
  id: string
  sources: [string]
  targets: [string]
}

export interface ElkGraph extends ElkInput {
  layoutOptions: Record<string, string>
  children: ElkInput[]
  edges: ElkEdgeInput[]
}

/** Wide enough for the label row: group icon, label text and the box total. */
export function boxMinWidth(label: string): number {
  return Math.max(160, Math.ceil(BOX_ICON_SIZE + 24 + label.length * 7.5 + 96))
}

const byKey = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0)

/** Edges in table order: (src, dst, kind). */
export function sortedEdges(edges: DiagramEdge[]): DiagramEdge[] {
  return [...edges].sort((a, b) => byKey(a.src, b.src) || byKey(a.dst, b.dst) || byKey(a.kind, b.kind))
}

/** The edges that are drawn (both ends are a drawn resource or box), with their ids e0, e1… */
export function drawnEdges(d: Diagram): (DiagramEdge & { id: string })[] {
  const ids = new Set([...d.boxes.map((b) => b.boxId), ...d.nodes.map((n) => n.nodeId)])
  return sortedEdges(d.edges)
    .filter((e) => e.src !== e.dst && ids.has(e.src) && ids.has(e.dst))
    .map((e, i) => ({ ...e, id: `e${i}` }))
}

export function toElkGraph(d: Diagram): ElkGraph {
  const kids = new Map<string | null, ElkInput[]>()
  const add = (parent: string | null, child: ElkInput) => {
    const list = kids.get(parent) ?? []
    list.push(child)
    kids.set(parent, list)
  }
  const boxes = [...d.boxes].sort((a, b) => byKey(a.boxId, b.boxId))
  const known = new Set(boxes.map((b) => b.boxId))
  for (const b of boxes) {
    add(b.parent !== null && known.has(b.parent) ? b.parent : null, {
      id: b.boxId,
      layoutOptions: {
        'elk.padding': BOX_PADDING,
        'elk.nodeSize.constraints': '[MINIMUM_SIZE]',
        'elk.nodeSize.minimum': `(${boxMinWidth(b.label)}, ${EMPTY_BOX.height})`,
      },
      children: [],
    })
  }
  for (const n of [...d.nodes].sort((a, b) => byKey(a.nodeId, b.nodeId))) {
    add(known.has(n.boxId) ? n.boxId : null, { id: n.nodeId, width: NODE.width, height: NODE.height })
  }
  // Boxes first (sorted by id), then resources (sorted by id), inside every parent.
  const fill = (n: ElkInput): ElkInput => {
    if (!n.children) return n
    const children = (kids.get(n.id) ?? []).map(fill)
    const sized = children.length === 0 ? { width: EMPTY_BOX.width, height: EMPTY_BOX.height } : {}
    return { id: n.id, ...sized, layoutOptions: n.layoutOptions, children }
  }
  return {
    id: 'root',
    layoutOptions: LAYOUT_OPTIONS,
    children: (kids.get(null) ?? []).map(fill),
    edges: drawnEdges(d).map((e) => ({ id: e.id, sources: [e.src], targets: [e.dst] })),
  }
}
