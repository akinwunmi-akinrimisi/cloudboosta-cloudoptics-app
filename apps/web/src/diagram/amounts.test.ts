// Displayed money adds up (standard S35, Review Focus 2). The server shares the parts out and
// sums the boxes (costmap/diagram_routes.py; property tests in test_costmap_local.py); this
// checks that the screens show its strings as they are: box totals are sums of the badges
// shown inside them, the title total is the sum of every badge plus "not drawn" plus any
// rounding line, "possible" shows no money, and nothing is converted or rounded here (B1).
import capture from '../api/__fixtures__/costmap-diagram.json'
import type { Diagram, DiagramBox, DiagramNode } from '../api/costmap'
import type { Shown } from '../lib/money'
import { diagramAmounts, nodeBadge, nodeBadgeLines, type DiagramAmounts } from './amounts'
import { showFor } from './testing'

const three = capture as Diagram
const usdView = showFor('USD')
const ngnView = showFor('NGN')

/** "$1,234.56" or "≈₦1,234.56" -> minor units. */
const minor = (text: string) => Math.round(Number(text.replace(/[^0-9.-]/g, '')) * 100)

/** Box totals = Σ badges inside; total = Σ badges + not drawn + rounding. */
function assertAddsUp(d: Diagram, a: DiagramAmounts) {
  const counted = d.nodes.filter((n) => !n.possible && n.allocatedUsd !== null)
  const inside = (boxId: string, n: DiagramNode) => {
    for (let at: string | null = n.boxId; at; at = d.boxes.find((b) => b.boxId === at)?.parent ?? null) {
      if (at === boxId) return true
    }
    return false
  }
  const sumOf = (texts: string[]) => texts.reduce((acc, t) => acc + minor(t), 0)
  for (const b of d.boxes) {
    const kids = counted.filter((n) => inside(b.boxId, n))
    if (kids.length === 0) continue
    expect(minor(a.box.get(b.boxId)!), b.boxId).toEqual(sumOf(kids.map((n) => a.node.get(n.nodeId)!)))
  }
  const lines = [...counted.map((n) => a.node.get(n.nodeId)!), ...(a.notDrawn ? [a.notDrawn] : []), ...(a.rounding ? [a.rounding] : [])]
  expect(minor(a.total)).toEqual(sumOf(lines))
  expect(minor(a.shared)).toEqual(sumOf(counted.filter((n) => n.shared).map((n) => a.node.get(n.nodeId)!)))
  for (const n of d.nodes.filter((x) => x.possible)) expect(a.node.get(n.nodeId)).toBeNull()
}

const ngn = (amount: string, estimated = false): Shown => ({
  amount,
  currency: 'NGN',
  kind: 'days',
  estimated,
  rate: null,
  rateDate: '2026-11-29',
  basis: 'official',
  noRate: false,
})

/** A NAT gateway split three ways, as the server sends it in naira (shared out, B1). */
function natSplit(estimated = false): Diagram {
  const box = (id: string): DiagramBox => ({ boxId: id, kind: 'subnet', label: id, parent: 'cloud', subnetType: 'public' })
  const node = (id: string, boxId: string, shown: string): DiagramNode => ({
    ...(three.nodes[0] as DiagramNode),
    nodeId: id,
    boxId,
    shared: true,
    possible: false,
    allocatedUsd: '15.273333',
    nodeCostUsd: '45.820000',
    allocatedShown: ngn(shown, estimated),
    nodeCostShown: ngn('73878.79', estimated),
  })
  return {
    ...three,
    boxes: [three.boxes[0]!, box('a'), box('b')],
    nodes: [node('n1', 'a', '24626.27'), node('n2', 'a', '24626.26'), node('n3', 'b', '24626.26')],
    edges: [],
    totalUsd: '45.820000',
    notDrawnUsd: '0.000000',
    roundingUsd: '0.000001',
    totalShown: ngn('73878.79', estimated),
    notDrawnShown: ngn('0.00', estimated),
    roundingShown: ngn('0.00', estimated),
    sharedShown: ngn('73878.79', estimated),
    boxShown: { cloud: ngn('73878.79', estimated), a: ngn('49252.53', estimated), b: ngn('24626.26', estimated) },
  }
}

describe('diagramAmounts', () => {
  it('the three tier capture adds up to 121.22 by hand', () => {
    const a = diagramAmounts(three, usdView)!
    expect(a.total).toBe('$121.22')
    expect(a.node.get(three.nodes.find((n) => n.label === 'shop-nat-a')!.nodeId)).toBe('$45.82')
    // AZ us-east-1a: shop-db 23.20 + the subnets inside it (0 + 45.82; 29.87 + 7.25).
    expect(a.box.get('az:111122223333:us-east-1:vpc-0a3t00000000000001:us-east-1a')).toBe('$106.14')
    expect(a.box.get('vpc:111122223333:us-east-1:vpc-0a3t00000000000001')).toBe('$116.87')
    expect(a.shared).toBe('$33.93')
    // One rule everywhere: a part is shown only when it shows money.
    expect(a.notDrawn).toBeNull()
    expect(a.rounding).toBeNull()
    assertAddsUp(three, a)
  })

  it("a NAT split three ways in naira shows the server's shared-out figures as they are", () => {
    const d = natSplit()
    const a = diagramAmounts(d, ngnView)!
    expect(['n1', 'n2', 'n3'].map((n) => a.node.get(n))).toEqual(['₦24,626.27', '₦24,626.26', '₦24,626.26'])
    expect(a.total).toBe('₦73,878.79')
    expect(a.box.get('a')).toBe('₦49,252.53')
    assertAddsUp(d, a)
    // An estimated rate is marked on every figure (CUR AC6).
    expect(diagramAmounts(natSplit(true), ngnView)!.total).toBe('≈₦73,878.79')
  })

  it('not drawn and rounding show only when they show money', () => {
    const d = { ...natSplit(), notDrawnShown: ngn('0.64'), roundingShown: ngn('-0.01') }
    const a = diagramAmounts(d, ngnView)!
    expect([a.notDrawn, a.rounding]).toEqual(['₦0.64', '-₦0.01'])
    const none = diagramAmounts(natSplit(), ngnView)!
    expect([none.notDrawn, none.rounding]).toEqual([null, null])
  })

  it('possible use shows the word and no money', () => {
    const shared = three.nodes.find((n) => n.label === 'shop-db')!
    const d: Diagram = {
      ...three,
      nodes: three.nodes.map((n) => (n === shared ? { ...n, possible: true, allocatedUsd: null, allocatedShown: null, rule: 'excluded_low_confidence' } : n)),
    }
    const a = diagramAmounts(d, usdView)!
    expect(a.node.get(shared.nodeId)).toBeNull()
    expect(nodeBadge(d.nodes.find((n) => n.nodeId === shared.nodeId)!, a, usdView)).toBe('possible')
  })

  it('shared badge says shared x of y', () => {
    const a = diagramAmounts(three, usdView)!
    const db = three.nodes.find((n) => n.label === 'shop-db')!
    expect(nodeBadge(db, a, usdView)).toBe('shared: $23.20 of $46.40')
    const nat = three.nodes.find((n) => n.label === 'shop-nat-a')!
    expect(nodeBadge(nat, a, usdView)).toBe('$45.82')
  })

  it('badge lines on the drawing: the amount on its own line, "shared" on its own line, no "of y"', () => {
    const db = three.nodes.find((n) => n.label === 'shop-db')!
    const nat = three.nodes.find((n) => n.label === 'shop-nat-a')!
    const usd = diagramAmounts(three, usdView)!
    expect(nodeBadgeLines(db, usd)).toEqual(['shared', '$23.20'])
    expect(nodeBadgeLines(nat, usd)).toEqual(['$45.82'])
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
      totalShown: null,
      notDrawnUsd: null,
      roundingUsd: null,
      nodes: three.nodes.map((n) => ({ ...n, allocatedUsd: null, nodeCostUsd: null, allocatedShown: null, nodeCostShown: null })),
    }
    expect(diagramAmounts(d, usdView)).toBeNull()
    expect(nodeBadge(d.nodes[0]!, null, usdView)).toBeNull()
  })
})
