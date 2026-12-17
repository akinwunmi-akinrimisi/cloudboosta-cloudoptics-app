/// <reference types="node" />
// draw.io export (ADR-023 §7, standard S36): an uncompressed mxfile that diagrams.net opens as
// native, editable AWS groups and resources. Checked here for structure; CI also validates the
// files written below against draw.io's published schema (mxfile-1.0.xsd).
import { mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

import neutralCapture from '../api/__fixtures__/costmap-diagram-neutral.json'
import type { Diagram } from '../api/costmap'
import pinned from './__fixtures__/drawio-aws4-styles.json'
import { DRAWIO_GROUP, DRAWIO_NEUTRAL, DRAWIO_RESOURCE, DRAWIO_LIBRARY_KEY } from './drawioStyles'
import { drawioIds, exportDrawio } from './exportDrawio'
import { NODE } from './elkGraph'
import { exportTop } from './exportHeader'
import { exportFileName } from './filename'
import { nodeBadgeLines } from './amounts'
import { HOSTILE, exportInputFor, hostileNames, mockIconFetch, serverless, threeTier } from './testing'
import type { Layout } from './types'

const neutral = neutralCapture as Diagram
const entries = pinned.entries as Record<string, { style: string }>

const parse = (xml: string) => {
  const doc = new DOMParser().parseFromString(xml, 'application/xml')
  expect(doc.querySelector('parsererror')).toBeNull()
  return doc
}
const cells = (doc: Document) => [...doc.querySelectorAll('root > mxCell')]
const cell = (doc: Document, id: string) => doc.querySelector(`mxCell[id="${id}"]`)!
const geo = (c: Element) => {
  const g = c.querySelector(':scope > mxGeometry')!
  const n = (a: string) => Number(g.getAttribute(a) ?? 0)
  return { x: n('x'), y: n('y'), width: n('width'), height: n('height'), el: g }
}
const htmlEscape = (s: string) =>
  s.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;')

async function drawio(d: Diagram = threeTier) {
  const i = await exportInputFor(d)
  const xml = exportDrawio(i)
  return { i, xml, doc: parse(xml), ids: drawioIds(d) }
}

/** The absolute origin of the cell an edge is parented to, in export coordinates. */
function originOf(layout: Layout, containerId: string, top: number) {
  if (containerId === 'root') return { x: 0, y: -top }
  const r = layout.boxes.get(containerId)!
  return { x: r.x, y: r.y }
}

afterEach(() => vi.restoreAllMocks())

describe('draw.io export', () => {
  it('drawio has mxfile diagram model root and cells 0 and 1', async () => {
    const { doc, i } = await drawio()
    const file = doc.documentElement
    expect(file.tagName).toBe('mxfile')
    expect(file.getAttribute('host')).toBe('Cloudoptics')
    expect(file.getAttribute('compressed')).toBe('false')
    const diagrams = file.querySelectorAll(':scope > diagram')
    expect(diagrams).toHaveLength(1)
    expect(diagrams[0]!.getAttribute('id')).toBe(i.diagram.groupId)
    expect(diagrams[0]!.getAttribute('name')).toBe('shop-prod')
    const model = diagrams[0]!.querySelector(':scope > mxGraphModel > root')!
    const [zero, one] = [...model.children]
    expect(zero!.getAttribute('id')).toBe('0')
    expect(zero!.hasAttribute('parent')).toBe(false)
    expect(one!.getAttribute('id')).toBe('1')
    expect(one!.getAttribute('parent')).toBe('0')
  })

  it('drawio ids unique and references resolve', async () => {
    for (const d of [threeTier, serverless(), neutral]) {
      const { doc } = await drawio(d)
      const ids = cells(doc).map((c) => c.getAttribute('id')!)
      expect(new Set(ids).size).toBe(ids.length)
      // No customer data in ids: n<index>, b<index>, e<index> and so on.
      for (const id of ids) expect(id).toMatch(/^(0|1|[a-z]\d+)$/)
      for (const c of cells(doc)) {
        for (const a of ['parent', 'source', 'target']) {
          const v = c.getAttribute(a)
          if (v !== null) expect(ids).toContain(v)
        }
      }
    }
  })

  it('every vertex and edge has one geometry', async () => {
    const { doc } = await drawio()
    for (const c of cells(doc).filter((x) => x.getAttribute('vertex') === '1' || x.getAttribute('edge') === '1')) {
      const gs = c.querySelectorAll(':scope > mxGeometry')
      expect(gs).toHaveLength(1)
      expect(gs[0]!.getAttribute('as')).toBe('geometry')
      if (c.getAttribute('edge') === '1') expect(gs[0]!.getAttribute('relative')).toBe('1')
    }
  })

  it('child geometry is relative to its container', async () => {
    const { doc, i, ids } = await drawio()
    const top = exportTop(i)
    for (const b of i.diagram.boxes) {
      const c = cell(doc, ids.box.get(b.boxId)!)
      const rel = i.layout.relative.get(b.boxId)!
      const g = geo(c)
      const atRoot = c.getAttribute('parent') === '1'
      expect(g).toMatchObject({ x: rel.x, y: rel.y + (atRoot ? top : 0), width: rel.width, height: rel.height })
      if (b.parent) expect(c.getAttribute('parent')).toBe(ids.box.get(b.parent))
      expect(c.getAttribute('style')).toContain('container=1;')
    }
    for (const n of i.diagram.nodes) {
      const c = cell(doc, ids.node.get(n.nodeId)!)
      expect(c.getAttribute('parent')).toBe(ids.box.get(n.boxId))
      const rel = i.layout.relative.get(n.nodeId)!
      const g = geo(c)
      // The icon is centred at the top of the resource's place, its label below it.
      expect(g.x + g.width / 2).toBeCloseTo(rel.x + rel.width / 2, 5)
      expect(g.y).toBeGreaterThanOrEqual(rel.y)
      expect(g.y + g.height).toBeLessThanOrEqual(rel.y + rel.height)
    }
  })

  it('edge parent is its elk container and points are relative', async () => {
    for (const d of [threeTier, serverless()]) {
      const { doc, i, ids } = await drawio(d)
      const top = exportTop(i)
      expect(i.layout.edges.length).toBeGreaterThan(0)
      for (const e of i.layout.edges) {
        const c = cell(doc, ids.edge.get(e.id)!)
        expect(c.getAttribute('edge')).toBe('1')
        expect(c.getAttribute('parent')).toBe(e.containerId === 'root' ? '1' : ids.box.get(e.containerId))
        const end = (id: string) => ids.node.get(id) ?? ids.box.get(id)
        expect(c.getAttribute('source')).toBe(end(e.src))
        expect(c.getAttribute('target')).toBe(end(e.dst))
        const o = originOf(i.layout, e.containerId, top)
        const pts = [...c.querySelectorAll(':scope > mxGeometry > Array[as="points"] > mxPoint')].map((p) => ({
          x: Number(p.getAttribute('x')),
          y: Number(p.getAttribute('y')),
        }))
        expect(pts).toEqual(e.points.slice(1, -1).map((p) => ({ x: p.x - o.x, y: p.y - o.y })))
      }
    }
  })

  it('aws styles equal the library strings', () => {
    for (const [key, style] of Object.entries(DRAWIO_GROUP)) {
      const lib = entries[DRAWIO_LIBRARY_KEY.group[key as keyof typeof DRAWIO_GROUP]]!.style
      // The library's Availability Zone and generic group are not containers; we add only that.
      expect(style).toBe(lib.includes('container=1;') ? lib : `${lib}container=1;`)
    }
    for (const [kind, style] of Object.entries(DRAWIO_RESOURCE)) {
      expect(style).toBe(entries[DRAWIO_LIBRARY_KEY.resource[kind]!]!.style)
    }
    // Every node kind the server sends has a style.
    for (const k of ['ec2_instance', 'ebs_volume', 'alb', 'nlb', 'nat_gateway', 'igw', 'vpce_gateway', 'vpce_interface', 'tgw_attachment',
      'vpc_peering', 'rds_instance', 'rds_cluster', 'elasticache', 'lambda', 'ecs_service', 'eks_cluster', 'eks_nodegroup', 'apigw_rest',
      'apigw_http', 'cloudfront', 's3_bucket', 'dynamodb_table', 'sqs_queue', 'sns_topic', 'route53_zone', 'elastic_ip', 'eigw', 'other'])
      expect(DRAWIO_RESOURCE[k]).toBeTruthy()
    expect(pinned.source).toMatchObject({ repository: 'jgraph/drawio', commit: '2b09b3e' })
  })

  it('cost badges are separate deletable text cells', async () => {
    const { doc, i, ids } = await drawio()
    const all = cells(doc)
    let seen = 0
    for (const n of i.diagram.nodes) {
      const lines = nodeBadgeLines(n, i.amounts)
      const badge = lines.length ? lines.map(htmlEscape).join('<br>') : null
      const c = cell(doc, ids.node.get(n.nodeId)!)
      if (badge) expect(c.getAttribute('value')).not.toContain(lines.at(-1))
      const text = all.find((x) => x.getAttribute('id') === ids.badge.get(n.nodeId))
      if (!badge) {
        expect(text).toBeUndefined()
        continue
      }
      seen += 1
      expect(text!.getAttribute('style')!.startsWith('text;')).toBe(true)
      expect(text!.getAttribute('vertex')).toBe('1')
      expect(text!.getAttribute('value')).toBe(badge)
      expect(geo(text!).height).toBe(lines.length * 14)
      expect(geo(text!).y + geo(text!).height).toBeLessThanOrEqual(geo(c).y + NODE.height)
      expect(text!.getAttribute('parent')).toBe(c.getAttribute('parent'))
      // Under the resource.
      expect(geo(text!).y).toBeGreaterThan(geo(c).y)
    }
    expect(seen).toBeGreaterThan(0)
  })

  it('a box total is on its own row under the box name, inside the box', async () => {
    const { doc, i, ids } = await drawio()
    let seen = 0
    for (const b of i.diagram.boxes) {
      const total = cells(doc).find((x) => x.getAttribute('id') === ids.total.get(b.boxId))
      if (!total) continue
      seen += 1
      const g = geo(total)
      const box = geo(cell(doc, ids.box.get(b.boxId)!))
      expect(total.getAttribute('parent')).toBe(ids.box.get(b.boxId))
      // Below the name row (draw.io draws a group's name in its top 24 px), above its contents (44).
      expect(g.y).toBeGreaterThanOrEqual(24)
      expect(g.y + g.height).toBeLessThanOrEqual(44)
      expect(g.x).toBeGreaterThanOrEqual(0)
      expect(g.x + g.width).toBeLessThanOrEqual(box.width)
      expect(total.getAttribute('style')).toContain('align=right')
    }
    expect(seen).toBeGreaterThan(3)
  })

  it('neutral mode names each box type in words', async () => {
    const { doc, ids } = await drawio(neutral)
    const value = (kind: string) => cell(doc, ids.box.get(neutral.boxes.find((b) => b.kind === kind)!.boxId)!).getAttribute('value')
    expect(value('region')).toBe('Region · us-east-1')
    expect(value('vpc')).toBe('VPC · shop-prod-vpc')
    expect(value('az')).toBe('Availability Zone · us-east-1a')
    expect(value('subnet')).toMatch(/^(Public|Private) subnet · /)
    const aws = await drawio()
    expect(cell(aws.doc, aws.ids.box.get(threeTier.boxes.find((b) => b.kind === 'vpc')!.boxId)!).getAttribute('value')).toBe('shop-prod-vpc')
  })

  it('a shared resource is labelled "shared" before costing', async () => {
    const d: Diagram = {
      ...threeTier,
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: threeTier.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null })),
    }
    const { doc, ids } = await drawio(d)
    for (const n of d.nodes) {
      const badge = cells(doc).find((x) => x.getAttribute('id') === ids.badge.get(n.nodeId))
      expect(badge?.getAttribute('value') ?? null).toBe(n.shared ? 'shared' : null)
    }
    expect(d.nodes.some((n) => n.shared)).toBe(true)
  })

  it('drawio escapes html labels so markup shows as text', async () => {
    const d = hostileNames()
    const { doc, xml, ids } = await drawio(d)
    expect(xml).not.toContain('<img')
    expect(xml).not.toContain('<script')
    for (const n of d.nodes) {
      const value = cell(doc, ids.node.get(n.nodeId)!).getAttribute('value')!
      expect(value).toBe(htmlEscape(n.label))
    }
    const values = cells(doc).map((c) => c.getAttribute('value'))
    for (const name of HOSTILE) expect(values).toContain(htmlEscape(name))
    expect(values).toContain(htmlEscape('</text><script>alert(1)</script>'))
    expect(doc.querySelector('diagram')!.getAttribute('name')).toBe('<b>shop</b> & "prod"')
    // Emoji and right-to-left text survive as written.
    expect(xml).toContain('🚀')
    expect(xml).toContain('مرحبا')
  })

  it('neutral exports contain no aws shapes', async () => {
    const { xml, doc } = await drawio(neutral)
    expect(xml).not.toContain('mxgraph.aws4')
    expect(xml).not.toContain('AWS Architecture Icons')
    const styles = new Set(cells(doc).map((c) => c.getAttribute('style')).filter(Boolean))
    for (const s of styles) expect(Object.values(DRAWIO_NEUTRAL).some((n) => s === n || s!.startsWith('edgeStyle='))).toBe(true)
  })

  it('drawio export makes no request at all', async () => {
    const { calls } = mockIconFetch()
    await drawio()
    expect(calls).toEqual([])
  })

  it('labels never carry arns or account ids', async () => {
    const { xml } = await drawio()
    expect(xml).not.toMatch(/arn:aws/)
    expect(xml).not.toContain('111122223333')
  })

  it('file names are sanitised', () => {
    expect(exportFileName('shop-prod', 'svg')).toBe('shop-prod.svg')
    expect(exportFileName('shop/prod <x>', 'drawio')).toBe('shop-prod-x.drawio')
    expect(exportFileName('a'.repeat(200), 'drawio.png')).toBe(`${'a'.repeat(80)}.drawio.png`)
    expect(exportFileName('', 'svg')).toBe('diagram.svg')
    expect(exportFileName('..', 'svg')).toBe('diagram.svg')
    expect(exportFileName('مرحبا', 'svg')).toBe('diagram.svg')
    expect(exportFileName('Tom & "Jerry".v2', 'svg')).toBe('Tom-Jerry-.v2.svg')
  })

  it('writes test-output files for the ci schema check', async () => {
    const dir = join(import.meta.dirname, '..', '..', 'test-output')
    mkdirSync(dir, { recursive: true })
    const files: Record<string, Diagram> = {
      'three-tier.drawio': threeTier,
      'serverless.drawio': serverless(),
      'neutral.drawio': neutral,
      'hostile-names.drawio': hostileNames(),
    }
    for (const [name, d] of Object.entries(files)) {
      const { xml } = await drawio(d)
      expect(xml.startsWith('<?xml version="1.0" encoding="UTF-8"?>\n<mxfile ')).toBe(true)
      writeFileSync(join(dir, name), xml, 'utf8')
    }
  })
})
