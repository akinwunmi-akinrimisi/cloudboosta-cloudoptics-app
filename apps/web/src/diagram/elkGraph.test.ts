// The ELK input (ADR-023 §12: "a snapshot of the ELK input"): deterministic and complete.
import capture from '../api/__fixtures__/costmap-diagram.json'
import type { Diagram } from '../api/costmap'
import { BOX_PADDING, LAYOUT_OPTIONS, NODE, toElkGraph, type ElkInput } from './elkGraph'

const diagram = capture as Diagram

function walk(n: ElkInput, out: ElkInput[] = []): ElkInput[] {
  out.push(n)
  for (const c of n.children ?? []) walk(c, out)
  return out
}

// Mulberry32: a small seeded generator, so a failure can be replayed.
function seeded(seed: number) {
  return () => {
    seed |= 0
    seed = (seed + 0x6d2b79f5) | 0
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}
function shuffle<T>(xs: T[], rand: () => number): T[] {
  const a = [...xs]
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(rand() * (i + 1))
    ;[a[i], a[j]] = [a[j]!, a[i]!]
  }
  return a
}

describe('toElkGraph', () => {
  it('elk input snapshot for the three tier capture', () => {
    expect(toElkGraph(diagram)).toMatchSnapshot()
  })

  it('uses the layered layout with nested hierarchy, orthogonal edges and a fixed seed', () => {
    const g = toElkGraph(diagram)
    expect(g.layoutOptions).toEqual(LAYOUT_OPTIONS)
    expect(LAYOUT_OPTIONS['elk.hierarchyHandling']).toBe('INCLUDE_CHILDREN')
    expect(LAYOUT_OPTIONS['elk.randomSeed']).toBe('1')
    const all = walk(g)
    // Every box and every node appears exactly once, nested as the containment tree.
    const ids = all.map((n) => n.id)
    expect(new Set(ids).size).toBe(ids.length)
    for (const b of diagram.boxes) expect(ids).toContain(b.boxId)
    for (const n of diagram.nodes) {
      const parent = all.find((p) => p.children?.some((c) => c.id === n.nodeId))
      expect(parent?.id).toBe(n.boxId)
      const el = all.find((x) => x.id === n.nodeId)!
      expect([el.width, el.height]).toEqual([NODE.width, NODE.height])
    }
    for (const b of diagram.boxes.filter((x) => x.parent)) {
      expect(all.find((p) => p.children?.some((c) => c.id === b.boxId))?.id).toBe(b.parent)
    }
    for (const b of diagram.boxes) {
      const el = all.find((x) => x.id === b.boxId)!
      expect(el.layoutOptions?.['elk.padding']).toBe(BOX_PADDING)
    }
    // One ELK edge per server edge whose ends are drawn, in (src, dst, kind) order.
    expect(g.edges.map((e) => [e.sources[0], e.targets[0]])).toEqual(
      [...diagram.edges]
        .sort((a, b) => a.src.localeCompare(b.src) || a.dst.localeCompare(b.dst) || a.kind.localeCompare(b.kind))
        .map((e) => [e.src, e.dst]),
    )
  })

  it('elk input is identical for shuffled diagram input', () => {
    const want = JSON.stringify(toElkGraph(diagram))
    const rand = seeded(7)
    for (let i = 0; i < 20; i++) {
      const shuffled: Diagram = {
        ...diagram,
        boxes: shuffle(diagram.boxes, rand),
        nodes: shuffle(diagram.nodes, rand),
        edges: shuffle(diagram.edges, rand),
      }
      expect(JSON.stringify(toElkGraph(shuffled))).toBe(want)
    }
  })

  it('leaves out edges whose ends are not drawn', () => {
    const d: Diagram = {
      ...diagram,
      edges: [
        ...diagram.edges,
        { src: 'not-drawn', dst: diagram.nodes[0]!.nodeId, kind: 'uses', provenance: 'config', confidence: null, via: [] },
      ],
    }
    expect(toElkGraph(d).edges).toHaveLength(diagram.edges.length)
  })
})
