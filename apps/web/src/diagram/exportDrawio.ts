// draw.io export (ADR-023 §7): an uncompressed mxfile (draw.io's mxfile-1.0.xsd) that opens in
// diagrams.net as native AWS groups and resources the customer can edit.
//   - Boxes are container vertices; a cell's geometry is relative to its parent box.
//   - Costs are separate text cells under each resource, so they can be deleted.
//   - Links are parented to the box ELK routed them in, with their bends relative to it.
//   - Ids are b<i>, n<i>, e<i>… in table order: no customer data in ids.
//   - Labels go under html=1 styles, so each is HTML-escaped first; the XML serialiser then
//     escapes it again. Markup in a name shows as text.
//   - Neutral mode uses built-in shapes only: no mxgraph.aws4 anywhere.
// Built with DOM methods and XMLSerializer, never by string concatenation.
import { nodeBadgeLines } from './amounts'
import {
  DRAWIO_GROUP,
  DRAWIO_NEUTRAL,
  DRAWIO_RESOURCE,
  DRAWIO_RESOURCE_SIZE,
  drawioEdgeStyle,
  type DrawioGroup,
} from './drawioStyles'
import { NODE, drawnEdges } from './elkGraph'
import { LINE_HEIGHT, exportLines, exportSize, exportTop, type ExportInput } from './exportHeader'
import { boxTitle, kindLabel, tableOrder } from './model'
import type { Diagram, DiagramBox, Rect } from './types'

export const DRAWIO_MIME = 'application/vnd.jgraph.mxfile'

const htmlEscape = (s: string) =>
  s.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;')

export interface DrawioIds {
  box: Map<string, string>
  node: Map<string, string>
  badge: Map<string, string>
  total: Map<string, string>
  edge: Map<string, string>
}

/** Cell ids: boxes by box id order, resources in table order, links in drawing order. */
export function drawioIds(d: Diagram): DrawioIds {
  const boxes = [...d.boxes].sort((x, y) => (x.boxId < y.boxId ? -1 : x.boxId > y.boxId ? 1 : 0))
  const nodes = tableOrder(d)
  return {
    box: new Map(boxes.map((b, i) => [b.boxId, `b${i}`])),
    total: new Map(boxes.map((b, i) => [b.boxId, `t${i}`])),
    node: new Map(nodes.map((n, i) => [n.nodeId, `n${i}`])),
    badge: new Map(nodes.map((n, i) => [n.nodeId, `c${i}`])),
    edge: new Map(drawnEdges(d).map((e, i) => [e.id, `e${i}`])),
  }
}

function groupOf(b: DiagramBox): DrawioGroup {
  switch (b.kind) {
    case 'aws_cloud':
    case 'account':
    case 'region':
    case 'vpc':
    case 'az':
    case 'asg':
      return b.kind
    case 'subnet':
      return b.subnetType === 'public' ? 'subnet_public' : b.subnetType === 'private' || b.subnetType === 'isolated' ? 'subnet_private' : 'generic'
    default:
      return 'generic'
  }
}

export function exportDrawio(i: ExportInput): string {
  const { diagram: d, layout } = i
  const aws = d.icons === 'aws'
  const ids = drawioIds(d)
  const top = exportTop(i)
  const size = exportSize(i)
  const doc = document.implementation.createDocument(null, 'mxfile', null)
  const file = doc.documentElement
  file.setAttribute('host', 'Cloudoptics')
  file.setAttribute('agent', 'Cloudoptics')
  file.setAttribute('modified', i.generatedAt.toISOString())
  file.setAttribute('type', 'device')
  file.setAttribute('compressed', 'false')
  file.setAttribute('pages', '1')
  const diagram = file.appendChild(doc.createElement('diagram'))
  diagram.setAttribute('id', d.groupId)
  diagram.setAttribute('name', d.name)
  const model = diagram.appendChild(doc.createElement('mxGraphModel'))
  const pageWidth = Math.max(850, Math.ceil(size.width))
  const pageHeight = Math.max(1100, Math.ceil(size.height))
  for (const [k, v] of Object.entries({
    dx: 0, dy: 0, grid: 1, gridSize: 10, guides: 1, tooltips: 1, connect: 1, arrows: 1, fold: 1, page: 1,
    pageScale: 1, pageWidth, pageHeight, math: 0, shadow: 0,
  })) model.setAttribute(k, String(v))
  const root = model.appendChild(doc.createElement('root'))

  const cell = (attrs: Record<string, string>) => {
    const c = root.appendChild(doc.createElement('mxCell'))
    for (const [k, v] of Object.entries(attrs)) c.setAttribute(k, v)
    return c
  }
  const geometry = (c: Element, r: Rect) => {
    const g = c.appendChild(doc.createElement('mxGeometry'))
    g.setAttribute('x', String(r.x))
    g.setAttribute('y', String(r.y))
    g.setAttribute('width', String(r.width))
    g.setAttribute('height', String(r.height))
    g.setAttribute('as', 'geometry')
    return g
  }
  const vertex = (id: string, parent: string, value: string, style: string, r: Rect) =>
    geometry(cell({ id, parent, value, style, vertex: '1' }), r)

  cell({ id: '0' })
  cell({ id: '1', parent: '0' })

  // Header, key and attribution: text cells at the top, one per line.
  exportLines(i).forEach((line, k) =>
    vertex(`h${k}`, '1', htmlEscape(line), k === 0 ? DRAWIO_NEUTRAL.title : DRAWIO_NEUTRAL.text, { x: 12, y: 12 + k * LINE_HEIGHT, width: size.width - 24, height: LINE_HEIGHT }),
  )

  const known = new Set(d.boxes.map((b) => b.boxId))
  const parentOf = (boxId: string | null) => (boxId !== null && known.has(boxId) ? ids.box.get(boxId)! : '1')
  // A cell at the top level sits below the header; one inside a box is relative to that box.
  const place = (r: Rect, parent: string): Rect => (parent === '1' ? { ...r, y: r.y + top } : r)

  // Boxes, parents before children (the containment tree, outermost first).
  const depth = (b: DiagramBox): number => {
    let n = 0
    let p = b.parent
    while (p !== null && known.has(p) && n < 32) {
      n += 1
      p = d.boxes.find((x) => x.boxId === p)!.parent
    }
    return n
  }
  const boxes = [...d.boxes].sort((x, y) => depth(x) - depth(y) || (ids.box.get(x.boxId)! < ids.box.get(y.boxId)! ? -1 : 1))
  for (const b of boxes) {
    const rel = layout.relative.get(b.boxId)
    if (!rel) continue
    const parent = parentOf(b.parent)
    const r = place(rel, parent)
    // The Internet, region and global services boxes and a subnet of unknown type use the
    // library's generic group.
    vertex(ids.box.get(b.boxId)!, parent, htmlEscape(boxTitle(d, b)), aws ? DRAWIO_GROUP[groupOf(b)] : DRAWIO_NEUTRAL.box, r)
    const total = i.amounts?.box.get(b.boxId)
    if (total) {
      vertex(ids.total.get(b.boxId)!, ids.box.get(b.boxId)!, htmlEscape(total), DRAWIO_NEUTRAL.total, {
        // On its own row under the box's name (as on screen), so it can't cover the name.
        x: 8,
        y: 26,
        width: Math.max(0, rel.width - 16),
        height: 16,
      })
    }
  }

  // Resources, each with its cost as a separate text cell under it.
  for (const n of tableOrder(d)) {
    const rel = layout.relative.get(n.nodeId)
    if (!rel) continue
    const parent = parentOf(n.boxId)
    const r = place(rel, parent)
    const cx = r.x + r.width / 2
    if (aws) {
      const style = DRAWIO_RESOURCE[n.kind] ?? DRAWIO_RESOURCE.other!
      const s = DRAWIO_RESOURCE_SIZE[n.kind] ?? DRAWIO_RESOURCE_SIZE.other!
      const k = NODE.icon / Math.max(s.width, s.height)
      const w = s.width * k
      const h = s.height * k
      vertex(ids.node.get(n.nodeId)!, parent, htmlEscape(n.label), style, { x: cx - w / 2, y: r.y + 6, width: w, height: h })
    } else {
      vertex(ids.node.get(n.nodeId)!, parent, `${htmlEscape(n.label)}<br>${htmlEscape(kindLabel(n.kind))}`, DRAWIO_NEUTRAL.node, {
        x: r.x + 4,
        y: r.y + 4,
        width: r.width - 8,
        height: 72,
      })
    }
    // One line each, as on screen: "shared" (also before costing), then each currency's amount.
    const badge = nodeBadgeLines(n, i.amounts)
    if (badge.length > 0) {
      vertex(ids.badge.get(n.nodeId)!, parent, badge.map(htmlEscape).join('<br>'), DRAWIO_NEUTRAL.badge, {
        x: r.x,
        y: r.y + 88,
        width: r.width,
        height: badge.length * 14,
      })
    }
  }

  // Links: parented to their ELK container, bends relative to it.
  const ends = (id: string) => ids.node.get(id) ?? ids.box.get(id)
  const provenance = new Map(drawnEdges(d).map((e) => [e.id, e.provenance]))
  for (const e of layout.edges) {
    const id = ids.edge.get(e.id)
    const source = ends(e.src)
    const target = ends(e.dst)
    if (!id || !source || !target) continue
    const inBox = e.containerId !== 'root' && known.has(e.containerId)
    const parent = inBox ? ids.box.get(e.containerId)! : '1'
    const origin = inBox ? layout.boxes.get(e.containerId)! : { x: 0, y: -top }
    const c = cell({ id, parent, style: drawioEdgeStyle(provenance.get(e.id) ?? 'config'), edge: '1', source, target })
    const g = c.appendChild(doc.createElement('mxGeometry'))
    g.setAttribute('relative', '1')
    g.setAttribute('as', 'geometry')
    const bends = e.points.slice(1, -1)
    if (bends.length > 0) {
      const arr = g.appendChild(doc.createElement('Array'))
      arr.setAttribute('as', 'points')
      for (const p of bends) {
        const pt = arr.appendChild(doc.createElement('mxPoint'))
        pt.setAttribute('x', String(p.x - origin.x))
        pt.setAttribute('y', String(p.y - origin.y))
      }
    }
  }

  return `<?xml version="1.0" encoding="UTF-8"?>\n${new XMLSerializer().serializeToString(doc)}`
}
