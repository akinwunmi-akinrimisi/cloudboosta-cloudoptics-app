/// <reference types="node" />
// Test helpers for the diagram exports: a laid-out diagram (ELK's bundled build; jsdom has no
// worker), the export input, and a fetch that serves the bundled icon files and records requests.
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import ELK from 'elkjs/lib/elk.bundled.js'
import { vi } from 'vitest'

import capture from '../api/__fixtures__/costmap-diagram.json'
import type { Diagram, DiagramBox, DiagramEdge, DiagramNode } from '../api/costmap'
import { decText, mulDec, parseDec, roundHalfEven } from '../lib/decimal'
import { showMoney, type Shown } from '../lib/money'
import { diagramAmounts, type ShowFn } from './amounts'
import type { ExportInput } from './exportHeader'
import { layoutDiagram } from './layout'
import type { Layout } from './types'

export const threeTier = capture as Diagram

export async function layoutOf(d: Diagram): Promise<Layout> {
  const elk = new ELK()
  const r = await layoutDiagram(d, { layout: (g) => elk.layout(g), terminateWorker: () => {} })
  if (!r.ok) throw new Error(r.reason)
  return r.layout
}

/** Lays out a server amount as the screens do, for a reader of `wanted`. */
/** A USD amount as the server sends it to a USD reader (a sum over days). */
export function usd(amount: string): Shown {
  return { amount, currency: 'USD', kind: 'days', estimated: false, rate: null, rateDate: null, basis: null, noRate: false }
}

export function showFor(wanted = 'USD'): ShowFn {
  return (s) => (s ? showMoney(s, wanted) : '—')
}

export async function exportInputFor(d: Diagram = threeTier, { wanted = 'USD' }: { wanted?: string } = {}): Promise<ExportInput> {
  const show = showFor(wanted)
  return {
    diagram: d,
    layout: await layoutOf(d),
    amounts: diagramAmounts(d, show),
    show,
    generatedAt: new Date('2026-12-16T10:00:00Z'),
  }
}

/** The names Review Focus 1 asks every export to show as text. */
export const HOSTILE = ['<img src=x onerror=alert(1)>', 'Tom & "Jerry"', "it's 🚀", 'مرحبا']

export function hostileNames(d: Diagram = threeTier): Diagram {
  const nodes = d.nodes.map((n, i) => ({ ...n, label: HOSTILE[i % HOSTILE.length]! }))
  const boxes = d.boxes.map((b) => (b.kind === 'vpc' ? { ...b, label: '</text><script>alert(1)</script>' } : b))
  return { ...d, name: '<b>shop</b> & "prod"', nodes, boxes }
}

/** A serverless application: API Gateway, Lambda, queues and tables, no VPC. */
export function serverless(d: Diagram = threeTier): Diagram {
  const base = d.nodes[0]!
  const region = d.boxes.find((b) => b.kind === 'region')!
  const services = d.boxes.find((b) => b.kind === 'region_services')!
  const global: DiagramBox = { boxId: 'global', kind: 'global_services', label: 'Global services', parent: 'cloud', subnetType: null }
  const node = (id: string, kind: string, label: string, boxId: string, usd: string): DiagramNode => ({
    ...base,
    nodeId: id,
    kind,
    label,
    shortId: id,
    boxId,
    shared: false,
    possible: false,
    spansAzs: 1,
    asg: null,
    standbyAz: null,
    nodeCostUsd: usd,
    allocatedUsd: usd,
    share: '1.00000',
    rule: 'own',
    note: null,
    source: null,
  })
  const nodes = [
    node('s:cdn', 'cloudfront', 'shop-cdn', global.boxId, '4.100000'),
    node('s:api', 'apigw_http', 'shop-api', services.boxId, '2.000000'),
    node('s:fn', 'lambda', 'shop-orders-fn', services.boxId, '6.500000'),
    node('s:q', 'sqs_queue', 'shop-orders-queue', services.boxId, '0.400000'),
    node('s:t', 'sns_topic', 'shop-events', services.boxId, '0.100000'),
    node('s:db', 'dynamodb_table', 'shop-orders', services.boxId, '3.300000'),
    node('s:b', 's3_bucket', 'shop-assets', services.boxId, '1.600000'),
  ]
  const edge = (src: string, dst: string, kind: string, provenance: DiagramEdge['provenance']): DiagramEdge => ({
    src,
    dst,
    kind,
    provenance,
    confidence: provenance === 'inferred' ? 'medium' : null,
    via: [],
  })
  const edges = [
    edge('s:cdn', 's:api', 'routes_to', 'config'),
    edge('s:cdn', 's:b', 'routes_to', 'config'),
    edge('s:api', 's:fn', 'targets', 'config'),
    edge('s:fn', 's:q', 'uses', 'inferred'),
    edge('s:fn', 's:db', 'uses', 'bill'),
    edge('s:q', 's:t', 'uses', 'customer'),
  ]
  const total = nodes.reduce((n, x) => n + Number(x.allocatedUsd), 0).toFixed(6)
  return {
    ...d,
    name: 'shop-serverless',
    boxes: [d.boxes.find((b) => b.kind === 'aws_cloud')!, region, services, global],
    nodes,
    edges,
    totalUsd: total,
    notDrawnUsd: '0.000000',
    roundingUsd: '0.000000',
  }
}

const PUBLIC = join(import.meta.dirname, '..', '..', 'public')

/** Serves files under public/ for same-origin icon URLs; records every request. */
export function mockIconFetch() {
  const calls: { url: string; method: string }[] = []
  const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = new URL(String(input instanceof Request ? input.url : input), window.location.href)
    calls.push({ url: url.href, method: init?.method ?? (input instanceof Request ? input.method : 'GET') })
    const base = import.meta.env.BASE_URL
    if (url.origin !== window.location.origin || !url.pathname.startsWith(base)) return new Response(null, { status: 404 })
    try {
      const bytes = readFileSync(join(PUBLIC, decodeURIComponent(url.pathname.slice(base.length))))
      return new Response(bytes, { status: 200, headers: { 'content-type': 'image/svg+xml' } })
    } catch {
      return new Response(null, { status: 404 })
    }
  })
  return { calls, spy }
}

/** Reads a Blob in jsdom (which lacks Blob.text in some versions). */
export function blobBytes(b: Blob): Promise<Uint8Array> {
  return new Promise((resolve, reject) => {
    const r = new FileReader()
    r.onload = () => resolve(new Uint8Array(r.result as ArrayBuffer))
    r.onerror = () => reject(r.error)
    r.readAsArrayBuffer(b)
  })
}

export async function blobText(b: Blob): Promise<string> {
  return new TextDecoder().decode(await blobBytes(b))
}

/**
 * The diagram as a reader of `currency` would get it, for layout tests only: every amount the
 * server sent times `rate` (exact decimals, half to even). The server shares the real ones out.
 */
export function inCurrency(d: Diagram, currency: string, rate: string, estimated = false): Diagram {
  const to = (s: Shown | null | undefined): Shown | null =>
    s ? { ...s, currency, estimated, rate, amount: decText(roundHalfEven(mulDec(parseDec(s.amount), parseDec(rate)), 2)) } : null
  return {
    ...d,
    totalShown: to(d.totalShown),
    notDrawnShown: to(d.notDrawnShown),
    roundingShown: to(d.roundingShown),
    notTiedShown: to(d.notTiedShown),
    sharedShown: to(d.sharedShown),
    boxShown: Object.fromEntries(Object.entries(d.boxShown ?? {}).map(([k, v]) => [k, to(v)!])),
    nodes: d.nodes.map((n) => ({ ...n, allocatedShown: to(n.allocatedShown), nodeCostShown: to(n.nodeCostShown) })),
  }
}
