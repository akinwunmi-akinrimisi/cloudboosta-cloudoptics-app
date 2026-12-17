// Layout through ELK (ADR-023 §7, standard S37). Tests run ELK in Node with elk.bundled.js;
// the app only ever runs it in the worker.
import ELK from 'elkjs/lib/elk.bundled.js'

import capture from '../api/__fixtures__/costmap-diagram.json'
import type { Diagram, DiagramNode } from '../api/costmap'
import {
  DRAW_MAX_NODES,
  LAYOUT_TIMEOUT_MS,
  clearLayoutCache,
  layoutDiagram,
  type ElkLike,
} from './layout'
import type { Layout, Rect } from './types'

const diagram = capture as Diagram

function nodeElk(): ElkLike & { terminated: number } {
  const elk = new ELK()
  return {
    terminated: 0,
    layout: (g) => elk.layout(g),
    terminateWorker() {
      this.terminated += 1
    },
  }
}

async function laidOut(d: Diagram = diagram): Promise<Layout> {
  const r = await layoutDiagram(d, nodeElk())
  if (!r.ok) throw new Error(`layout failed: ${r.reason}`)
  return r.layout
}

const inside = (inner: Rect, outer: Rect) =>
  inner.x >= outer.x - 0.01 &&
  inner.y >= outer.y - 0.01 &&
  inner.x + inner.width <= outer.x + outer.width + 0.01 &&
  inner.y + inner.height <= outer.y + outer.height + 0.01

const onBorder = (p: { x: number; y: number }, r: Rect) => {
  const within = (v: number, lo: number, hi: number) => v >= lo - 0.5 && v <= hi + 0.5
  const onX = Math.abs(p.x - r.x) < 0.5 || Math.abs(p.x - (r.x + r.width)) < 0.5
  const onY = Math.abs(p.y - r.y) < 0.5 || Math.abs(p.y - (r.y + r.height)) < 0.5
  return (onX && within(p.y, r.y, r.y + r.height)) || (onY && within(p.x, r.x, r.x + r.width))
}

beforeEach(() => clearLayoutCache())

describe('layoutDiagram', () => {
  it('layout is deterministic', async () => {
    const a = await laidOut()
    clearLayoutCache()
    const b = await laidOut()
    expect(b).toEqual(a)
    expect(a.elkVersion).toBe('0.12.2')
  })

  it('nested boxes contain their children', async () => {
    const l = await laidOut()
    for (const n of diagram.nodes) {
      expect(inside(l.nodes.get(n.nodeId)!, l.boxes.get(n.boxId)!), n.label).toBe(true)
    }
    for (const b of diagram.boxes) {
      const r = l.boxes.get(b.boxId)!
      expect(r.width).toBeGreaterThan(0)
      if (b.parent) expect(inside(r, l.boxes.get(b.parent)!), b.label).toBe(true)
      expect(inside(r, { x: 0, y: 0, width: l.width, height: l.height })).toBe(true)
    }
    // Relative positions add up to the absolute ones.
    for (const b of diagram.boxes.filter((x) => x.parent)) {
      const rel = l.relative.get(b.boxId)!
      const parent = l.boxes.get(b.parent!)!
      expect(parent.x + rel.x).toBeCloseTo(l.boxes.get(b.boxId)!.x)
      expect(parent.y + rel.y).toBeCloseTo(l.boxes.get(b.boxId)!.y)
    }
  })

  it('edge points are absolute after conversion', async () => {
    const l = await laidOut()
    expect(l.edges).toHaveLength(diagram.edges.length)
    const rect = (id: string) => l.nodes.get(id) ?? l.boxes.get(id)!
    for (const e of l.edges) {
      expect(e.points.length).toBeGreaterThanOrEqual(2)
      // ELK gives section points relative to the edge's container; converted, they touch the ends.
      expect(onBorder(e.points[0]!, rect(e.src)), `${e.id} start`).toBe(true)
      expect(onBorder(e.points.at(-1)!, rect(e.dst)), `${e.id} end`).toBe(true)
      expect(e.containerId === 'root' || l.boxes.has(e.containerId)).toBe(true)
    }
  })

  it('reuses a layout for the same input', async () => {
    const elk = nodeElk()
    const spy = vi.spyOn(elk, 'layout')
    await layoutDiagram(diagram, elk)
    await layoutDiagram({ ...diagram, nodes: [...diagram.nodes].reverse() }, elk)
    expect(spy).toHaveBeenCalledTimes(1)
  })

  it('over 300 resources returns too_many without calling elk', async () => {
    const base = diagram.nodes[0]!
    const nodes: DiagramNode[] = Array.from({ length: DRAW_MAX_NODES + 1 }, (_, i) => ({
      ...base,
      nodeId: `n${i}`,
      label: `n${i}`,
    }))
    const elk = nodeElk()
    const spy = vi.spyOn(elk, 'layout')
    expect(await layoutDiagram({ ...diagram, nodes }, elk)).toEqual({ ok: false, reason: 'too_many' })
    expect(spy).not.toHaveBeenCalled()
    // Exactly 300 is still drawn.
    expect(DRAW_MAX_NODES).toBe(300)
  })

  it('falls back when layout times out', async () => {
    vi.useFakeTimers()
    try {
      const elk = { layout: vi.fn(() => new Promise<never>(() => {})), terminateWorker: vi.fn() }
      const pending = layoutDiagram(diagram, elk)
      await vi.advanceTimersByTimeAsync(LAYOUT_TIMEOUT_MS)
      expect(await pending).toEqual({ ok: false, reason: 'timeout' })
      expect(elk.terminateWorker).toHaveBeenCalledTimes(1)
      expect(LAYOUT_TIMEOUT_MS).toBe(20_000)
    } finally {
      vi.useRealTimers()
    }
  })

  it('failed layout returns failed', async () => {
    const elk = { layout: vi.fn(() => Promise.reject(new Error('worker blocked'))), terminateWorker: vi.fn() }
    expect(await layoutDiagram(diagram, elk)).toEqual({ ok: false, reason: 'failed' })
  })
})
