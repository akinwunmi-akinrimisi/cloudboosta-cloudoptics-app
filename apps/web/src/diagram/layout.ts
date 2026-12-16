// Lays a diagram out with ELK in a Web Worker (ADR-023 §7; standards S33, S37).
//
// The worker is elkjs's own lib/elk-worker.min.js, unmodified, emitted as a separate asset by
// the `?url` import (never re-minified, never preloaded; scripts/check-bundle-size.mjs checks
// it is byte-identical and within its own budget). It is fetched only when a diagram is drawn.
// Layout never runs on the main thread in the app; tests pass an ELK from elk.bundled.js.
import ELK, { type ElkExtendedEdge, type ElkNode } from 'elkjs/lib/elk-api.js'
import elkWorkerUrl from 'elkjs/lib/elk-worker.min.js?url'

import { toElkGraph, type ElkGraph } from './elkGraph'
import type { Diagram, Layout, Point, Rect, RoutedEdge } from './types'

export const LAYOUT_TIMEOUT_MS = 20_000
/** Above this many resources the page shows the table instead (S37). */
export const DRAW_MAX_NODES = 300
export const ELK_VERSION = '0.12.2'

export type LayoutFailure = 'too_many' | 'timeout' | 'failed'
export type LayoutResult = { ok: true; layout: Layout } | { ok: false; reason: LayoutFailure }

/** What we need of ELK: elk-api in the app, elk.bundled in tests. */
export interface ElkLike {
  layout(graph: ElkNode): Promise<ElkNode>
  terminateWorker(): void
}

/** An ELK whose layouts run in a worker made from the unmodified elk-worker.min.js. */
export function createElk(): ElkLike {
  return new ELK({ algorithms: ['layered'], workerFactory: () => new Worker(elkWorkerUrl) })
}

// Same input, same ELK version, randomSeed 1: same drawing. Re-renders and exports reuse it.
const CACHE_SIZE = 8
const cache = new Map<string, Layout>()

export function clearLayoutCache(): void {
  cache.clear()
}

export async function layoutDiagram(
  d: Diagram,
  elk: ElkLike = createElk(),
  timeoutMs: number = LAYOUT_TIMEOUT_MS,
): Promise<LayoutResult> {
  if (d.nodes.length > DRAW_MAX_NODES) return { ok: false, reason: 'too_many' }
  const graph = toElkGraph(d)
  const key = JSON.stringify(graph)
  const hit = cache.get(key)
  if (hit) return { ok: true, layout: hit }
  let timer: ReturnType<typeof setTimeout> | undefined
  const timeout = new Promise<'timeout'>((resolve) => {
    timer = setTimeout(() => resolve('timeout'), timeoutMs)
  })
  try {
    // ELK writes its results into the graph it is given: give it a copy.
    const result = await Promise.race([elk.layout(structuredClone(graph) as ElkNode), timeout])
    if (result === 'timeout') {
      elk.terminateWorker()
      return { ok: false, reason: 'timeout' }
    }
    const layout = toLayout(result)
    cache.set(key, layout)
    if (cache.size > CACHE_SIZE) cache.delete(cache.keys().next().value as string)
    return { ok: true, layout }
  } catch {
    elk.terminateWorker()
    return { ok: false, reason: 'failed' }
  } finally {
    clearTimeout(timer)
  }
}

/** ELK's relative coordinates to absolute ones; edge sections to point lists. */
export function toLayout(laidOut: ElkNode): Layout {
  const boxes = new Map<string, Rect>()
  const nodes = new Map<string, Rect>()
  const relative = new Map<string, Rect>()
  const origin = new Map<string, Point>([[laidOut.id, { x: 0, y: 0 }]])
  const visit = (n: ElkNode, parent: Point) => {
    const rel = { x: n.x ?? 0, y: n.y ?? 0, width: n.width ?? 0, height: n.height ?? 0 }
    const abs = { ...rel, x: parent.x + rel.x, y: parent.y + rel.y }
    relative.set(n.id, rel)
    origin.set(n.id, abs)
    // Boxes always carry a children list (elkGraph.ts); resources never do.
    ;(n.children ? boxes : nodes).set(n.id, abs)
    for (const c of n.children ?? []) visit(c, abs)
  }
  for (const c of laidOut.children ?? []) visit(c, { x: 0, y: 0 })
  const edges: RoutedEdge[] = ((laidOut.edges ?? []) as ElkExtendedEdge[]).map((e) => {
    // ELK gives section points relative to the edge's container (the `container` it reports).
    const containerId = e.container ?? laidOut.id
    const at = origin.get(containerId) ?? { x: 0, y: 0 }
    const points = (e.sections ?? []).flatMap((s) => [s.startPoint, ...(s.bendPoints ?? []), s.endPoint])
    return {
      id: e.id,
      src: e.sources[0]!,
      dst: e.targets[0]!,
      points: points.map((p) => ({ x: at.x + p.x, y: at.y + p.y })),
      containerId,
    }
  })
  return { width: laidOut.width ?? 0, height: laidOut.height ?? 0, boxes, nodes, edges, relative, elkVersion: ELK_VERSION }
}

export type { ElkGraph }
