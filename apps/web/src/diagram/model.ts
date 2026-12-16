// Shared reading of a diagram: table order, where a resource is, and links in plain words.
// The diagram, the table, the keyboard order and the exports all use these.
import { kindLabel } from '../pages/applications/words'
import { drawnEdges } from './elkGraph'
import type { Diagram, DiagramBox, DiagramEdge, DiagramNode } from './types'

/** The boxes from the outermost down to `boxId` (AWS Cloud left out: it is everywhere). */
export function boxChain(d: Diagram, boxId: string): DiagramBox[] {
  const byId = new Map(d.boxes.map((b) => [b.boxId, b]))
  const chain: DiagramBox[] = []
  for (let at = byId.get(boxId); at; at = at.parent ? byId.get(at.parent) : undefined) chain.unshift(at)
  return chain.filter((b) => b.kind !== 'aws_cloud')
}

/** "us-east-1 › shop-prod-vpc › us-east-1a › Public subnet · shop-public-a". */
export function whereText(d: Diagram, n: Pick<DiagramNode, 'boxId'>): string {
  const chain = boxChain(d, n.boxId)
  return chain.length ? chain.map((b) => b.label).join(' › ') : 'AWS Cloud'
}

/** Resources in reading order: by place, then name. Arrow keys follow it too. */
export function tableOrder(d: Diagram): DiagramNode[] {
  const key = (n: DiagramNode) => [whereText(d, n), n.label, n.nodeId] as const
  return [...d.nodes].sort((a, b) => {
    const [x, y] = [key(a), key(b)]
    for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return x[i]! < y[i]! ? -1 : 1
    return 0
  })
}

/** A link end: a resource's label, or a box's (Internet, a subnet). */
export function endName(d: Diagram, id: string): string {
  return d.nodes.find((n) => n.nodeId === id)?.label ?? d.boxes.find((b) => b.boxId === id)?.label ?? id
}

const LINK: Record<string, string> = {
  targets: 'Sends traffic to',
  routes_to: 'Routes to',
  uses: 'Uses',
  attached: 'Attached to',
  member_of: 'Part of',
}
const VIA: Record<string, string> = { target_group: 'a target group', route_table: 'a route table' }

/** "Routes to (through a route table)". */
export function linkText(e: Pick<DiagramEdge, 'kind' | 'via'>): string {
  const verb = LINK[e.kind] ?? e.kind.replaceAll('_', ' ').replace(/^./, (c) => c.toUpperCase())
  const via = e.via.map((v) => VIA[v] ?? v.replaceAll('_', ' '))
  return via.length ? `${verb} (through ${via.join(' and ')})` : verb
}

/** How we know about a link, in words (never colour alone). */
export function provenanceText(e: Pick<DiagramEdge, 'provenance' | 'confidence'>): string {
  switch (e.provenance) {
    case 'config':
      return 'Read from your configuration'
    case 'derived':
      return 'Worked out from your configuration'
    case 'inferred':
      return e.confidence ? `Inferred (${e.confidence} confidence)` : 'Inferred'
    case 'customer':
      return 'Added by your team'
    case 'bill':
      return 'Seen only on the bill'
  }
}

/** The links in table order, with their drawing ids. */
export function tableLinks(d: Diagram) {
  return drawnEdges(d)
}

/** Shared, possible, spans AZs, standby, Auto Scaling group: as sentences. */
export function nodeNotes(n: DiagramNode): string[] {
  const out: string[] = []
  if (n.shared) out.push('Shared with other applications.')
  if (n.possible) out.push('Possible use, not counted.')
  if (n.spansAzs > 1) out.push(`Spans ${n.spansAzs} Availability Zones.`)
  if (n.standbyAz) out.push(`Standby in ${n.standbyAz}.`)
  if (n.asg) out.push(`Auto Scaling group: ${n.asg}.`)
  return out
}

export { kindLabel }

/** A link as a sentence from one resource's side: "Uses shop-db", "shop-alb sends traffic to it". */
export function linkSentence(d: Diagram, e: Pick<DiagramEdge, 'src' | 'dst' | 'kind' | 'via'>, nodeId: string): string {
  const text = linkText(e)
  if (e.src === nodeId) {
    const [verb, ...rest] = text.split(' (')
    return `${verb} ${endName(d, e.dst)}${rest.length ? ` (${rest.join(' (')}` : ''}`
  }
  const [verb, ...rest] = text.split(' (')
  return `${endName(d, e.src)} ${verb!.charAt(0).toLowerCase()}${verb!.slice(1)} it${rest.length ? ` (${rest.join(' (')}` : ''}`
}
