// Displayed money adds up (standard S35, Review Focus 2): one share-out per diagram and view,
// box totals are sums of the badges shown inside them, the title total is the sum of every
// badge plus "not drawn" plus any rounding line, and "possible" shows no money.
import capture from '../api/__fixtures__/costmap-diagram.json'
import type { Diagram, DiagramBox, DiagramNode } from '../api/costmap'
import type { CurrencyMode, FxRate } from '../lib/currency'
import { diagramAmounts, nodeBadge, nodeBadgeLines, type DiagramAmounts } from './amounts'

const three = capture as Diagram
const NGN: FxRate = { currency: 'NGN', rate: 1612.37 }

/** "$1,234.56" or "≈₦1,234.56" -> minor units; "both" is two of them. */
const minor = (text: string) => Math.round(Number(text.replace(/[^0-9.-]/g, '')) * 100)
const parts = (text: string) => text.split(' · ').map(minor)

/** For each shown currency: box totals = Σ badges inside; total = Σ badges + not drawn + rounding. */
function assertAddsUp(d: Diagram, a: DiagramAmounts) {
  const counted = d.nodes.filter((n) => !n.possible && n.allocatedUsd !== null)
  const inside = (boxId: string, n: DiagramNode) => {
    for (let at: string | null = n.boxId; at; at = d.boxes.find((b) => b.boxId === at)?.parent ?? null) {
      if (at === boxId) return true
    }
    return false
  }
  const width = parts(a.total).length
  const sumOf = (texts: string[]) =>
    texts.reduce((acc, t) => acc.map((v, i) => v + parts(t)[i]!), Array<number>(width).fill(0))
  for (const b of d.boxes) {
    const kids = counted.filter((n) => inside(b.boxId, n))
    if (kids.length === 0) continue
    expect(parts(a.box.get(b.boxId)!), b.boxId).toEqual(sumOf(kids.map((n) => a.node.get(n.nodeId)!)))
  }
  const lines = [...counted.map((n) => a.node.get(n.nodeId)!), ...(a.notDrawn ? [a.notDrawn] : []), ...(a.rounding ? [a.rounding] : [])]
  expect(parts(a.total)).toEqual(sumOf(lines))
  expect(parts(a.shared)).toEqual(sumOf(counted.filter((n) => n.shared).map((n) => a.node.get(n.nodeId)!)))
  for (const n of d.nodes.filter((x) => x.possible)) expect(a.node.get(n.nodeId)).toBeNull()
}

// Mulberry32, so a failing case can be replayed from its seed.
function seeded(seed: number) {
  return () => {
    seed |= 0
    seed = (seed + 0x6d2b79f5) | 0
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

const micro = (n: number) => (n / 1e6).toFixed(6)

/** A random containment tree with random costs, the identity the server guarantees:
 * total = Σ allocated (each rounded to the micro-dollar) + not drawn + rounding. */
function randomDiagram(rand: () => number): Diagram {
  const boxes: DiagramBox[] = [{ boxId: 'cloud', kind: 'aws_cloud', label: 'AWS Cloud', parent: null, subnetType: null }]
  const nBoxes = 1 + Math.floor(rand() * 8)
  for (let i = 0; i < nBoxes; i++) {
    const parent = boxes[Math.floor(rand() * boxes.length)]!.boxId
    boxes.push({ boxId: `b${i}`, kind: 'subnet', label: `b${i}`, parent, subnetType: 'private' })
  }
  const nodes: DiagramNode[] = []
  const nNodes = 1 + Math.floor(rand() * 25)
  let drawn = 0
  for (let i = 0; i < nNodes; i++) {
    const possible = rand() < 0.1
    const shared = rand() < 0.3
    // Thirds of awkward amounts: a NAT split three ways, sub-cent lines, zero, credits.
    const whole = Math.floor(rand() * 200_000_000) - (rand() < 0.05 ? 50_000_000 : 0)
    const share = shared ? [1 / 3, 0.5, 0.25, 2 / 3][Math.floor(rand() * 4)]! : 1
    const allocated = possible ? null : Math.round(whole * share)
    if (allocated !== null) drawn += allocated
    nodes.push({
      ...(three.nodes[0] as DiagramNode),
      nodeId: `n${i}`,
      label: `n${i}`,
      boxId: boxes[Math.floor(rand() * boxes.length)]!.boxId,
      possible,
      shared,
      nodeCostUsd: micro(whole),
      allocatedUsd: allocated === null ? null : micro(allocated),
      share: share.toFixed(5),
      rule: possible ? 'excluded_low_confidence' : shared ? 'nat_enis' : 'own',
    })
  }
  const notDrawn = rand() < 0.5 ? 0 : Math.floor(rand() * 9_000_000)
  // At most half a micro-dollar per line: the per-line rounding the server reports.
  const rounding = Math.round((rand() - 0.5) * nNodes)
  return {
    ...three,
    boxes,
    nodes,
    edges: [],
    totalUsd: micro(drawn + notDrawn + rounding),
    notDrawnUsd: micro(notDrawn),
    roundingUsd: micro(rounding),
  }
}

describe('diagramAmounts', () => {
  it('displayed parts add up in every view', () => {
    const rand = seeded(20261216)
    const views: [FxRate | null, CurrencyMode][] = [
      [null, 'usd'],
      [NGN, 'local'],
      [NGN, 'both'],
      [{ currency: 'NGN', rate: 1612.37, estimated: true }, 'both'],
      [{ currency: 'EUR', rate: 0.9137 }, 'local'],
    ]
    for (let i = 0; i < 200; i++) {
      const d = randomDiagram(rand)
      for (const [fx, view] of views) assertAddsUp(d, diagramAmounts(d, fx, view)!)
    }
  })

  it('the three tier capture adds up to 121.22 by hand', () => {
    const a = diagramAmounts(three, null, 'usd')!
    expect(a.total).toBe('$121.22')
    expect(a.node.get(three.nodes.find((n) => n.label === 'shop-nat-a')!.nodeId)).toBe('$45.82')
    // AZ us-east-1a: shop-db 23.20 + the subnets inside it (0 + 45.82; 29.87 + 7.25).
    expect(a.box.get('az:111122223333:us-east-1:vpc-0a3t00000000000001:us-east-1a')).toBe('$106.14')
    expect(a.box.get('vpc:111122223333:us-east-1:vpc-0a3t00000000000001')).toBe('$116.87')
    expect(a.shared).toBe('$33.93')
    // One rule everywhere: a part is shown only when it shows money in a displayed currency.
    expect(a.notDrawn).toBeNull()
    expect(a.rounding).toBeNull()
    assertAddsUp(three, a)
  })

  it('a NAT split three ways in naira adds up after rounding', () => {
    // 45.82 / 3 = 15.273333… per application; at ₦1,612.37/$ that is ₦24,626.36 and a third.
    const box = (id: string): DiagramBox => ({ boxId: id, kind: 'subnet', label: id, parent: 'cloud', subnetType: 'public' })
    const node = (id: string, boxId: string, allocated: string): DiagramNode => ({
      ...(three.nodes[0] as DiagramNode),
      nodeId: id,
      boxId,
      shared: true,
      possible: false,
      allocatedUsd: allocated,
      nodeCostUsd: '45.820000',
    })
    const d: Diagram = {
      ...three,
      boxes: [three.boxes[0]!, box('a'), box('b')],
      nodes: [node('n1', 'a', '15.273333'), node('n2', 'a', '15.273333'), node('n3', 'b', '15.273333')],
      edges: [],
      totalUsd: '45.820000',
      notDrawnUsd: '0.000000',
      roundingUsd: '0.000001',
    }
    for (const view of ['usd', 'local', 'both'] as const) {
      const a = diagramAmounts(d, NGN, view)!
      assertAddsUp(d, a)
      if (view === 'usd') expect(a.total).toBe('$45.82')
      if (view === 'local') expect(a.total).toBe('₦73,878.79')
    }
    // Each badge on its own would round to $15.27: three of them show $45.81, not $45.82.
    const usd = diagramAmounts(d, null, 'usd')!
    expect(['n1', 'n2', 'n3'].map((n) => usd.node.get(n))).toEqual(['$15.28', '$15.27', '$15.27'])
  })

  it('a truncated drawing keeps the identity through the not drawn line', () => {
    const d: Diagram = { ...three, truncated: true, totalUsd: '130.220000', notDrawnUsd: '9.000000' }
    const a = diagramAmounts(d, NGN, 'both')!
    expect(a.notDrawn).toBe('$9.00 · ₦14,511.33')
    assertAddsUp(d, a)
  })

  it('not drawn and rounding show only when they show money in a displayed currency', () => {
    // 0.0004 USD is $0.00 but ₦0.64 at ₦1,612.37/$: hidden in USD, shown in naira and both.
    const d: Diagram = { ...three, totalUsd: '121.220800', notDrawnUsd: '0.000400', roundingUsd: '0.000400' }
    const usd = diagramAmounts(d, null, 'usd')!
    expect([usd.notDrawn, usd.rounding]).toEqual([null, null])
    assertAddsUp(d, usd)
    const local = diagramAmounts(d, NGN, 'local')!
    // Each is shared out with the badges (largest remainder), so one may get the extra kobo.
    expect(local.notDrawn).toMatch(/^₦0\.6[45]$/)
    expect(local.rounding).toMatch(/^₦0\.6[45]$/)
    assertAddsUp(d, local)
    const both = diagramAmounts(d, NGN, 'both')!
    expect(both.notDrawn).toMatch(/^\$0\.00 · ₦0\.6[45]$/)
    assertAddsUp(d, both)
  })

  it('possible use shows the word and no money', () => {
    const shared = three.nodes.find((n) => n.label === 'shop-db')!
    const d: Diagram = {
      ...three,
      nodes: three.nodes.map((n) => (n === shared ? { ...n, possible: true, allocatedUsd: null, rule: 'excluded_low_confidence' } : n)),
      totalUsd: '98.020000',
    }
    const a = diagramAmounts(d, null, 'usd')!
    expect(a.node.get(shared.nodeId)).toBeNull()
    expect(nodeBadge(d.nodes.find((n) => n.nodeId === shared.nodeId)!, a, null, 'usd')).toBe('possible')
    expect(a.total).toBe('$98.02')
    assertAddsUp(d, a)
  })

  it('shared badge says shared x of y', () => {
    const a = diagramAmounts(three, null, 'usd')!
    const db = three.nodes.find((n) => n.label === 'shop-db')!
    expect(nodeBadge(db, a, null, 'usd')).toBe('shared: $23.20 of $46.40')
    const nat = three.nodes.find((n) => n.label === 'shop-nat-a')!
    expect(nodeBadge(nat, a, null, 'usd')).toBe('$45.82')
  })

  it('badge lines on the drawing: one amount per line, "shared" on its own line, no "of y"', () => {
    const db = three.nodes.find((n) => n.label === 'shop-db')!
    const nat = three.nodes.find((n) => n.label === 'shop-nat-a')!
    const usd = diagramAmounts(three, null, 'usd')!
    expect(nodeBadgeLines(db, usd)).toEqual(['shared', '$23.20'])
    expect(nodeBadgeLines(nat, usd)).toEqual(['$45.82'])
    const both = diagramAmounts(three, NGN, 'both')!
    expect(nodeBadgeLines(db, both)).toEqual(['shared', '$23.20', both.node.get(db.nodeId)!.split(' · ')[1]])
    expect(nodeBadgeLines(nat, both)).toHaveLength(2)
    expect(nodeBadgeLines({ ...db, possible: true }, usd)).toEqual(['possible'])
    // Before costing a shared resource still says so in words, not only by its dashed outline.
    expect(nodeBadgeLines(db, null)).toEqual(['shared'])
    expect(nodeBadgeLines(nat, null)).toEqual([])
  })

  it('has no money before costing', () => {
    const d: Diagram = {
      ...three,
      costState: 'pending',
      totalUsd: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: three.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null })),
    }
    expect(diagramAmounts(d, null, 'usd')).toBeNull()
    expect(nodeBadge(d.nodes[0]!, null, null, 'usd')).toBeNull()
  })
})
