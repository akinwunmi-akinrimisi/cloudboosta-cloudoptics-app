// The demo's application diagrams (DemoApi), drawn from the demo estate (demoCostmap.ts) with
// the demo's cost lines (demoCosts.ts), placed the way the server's costmap/diagram.py places
// them. So every figure on a demo diagram is the one the demo's cost panel shows.
//
// shop-prod is the three-tier application: an internet-facing load balancer across two
// Availability Zones, two web servers, a disk, its database, a shared database it probably uses,
// and a NAT gateway it shares with reports (split by network interfaces, an estimate). Orders is
// serverless (a function, a table and a queue) with one possible use of the shared database.
import type { CouldntSee, Diagram, DiagramBox, DiagramEdge, DiagramNode, SubnetType } from './costmap'
import { demoApplicationCosts, demoMapCosts } from './demoCosts'
import { demoDetail, type DemoGroups } from './demoCostmap'
import { addDec, decText, demoCostShown, demoParts, parseDec, roundHalfEven } from './demoMoney'
import type { Dec } from '../lib/decimal'
import { minorDigits, type Shown } from '../lib/money'

const ACCOUNT = '210987654321'
const REGION = 'eu-west-1'
const VPC = 'vpc-0a1demo000001'
const REGION_SERVICES = new Set(['s3_bucket', 'dynamodb_table', 'sqs_queue', 'sns_topic', 'lambda', 'apigw_rest', 'apigw_http'])
const VPC_EDGE = new Set(['igw', 'eigw', 'vpce_gateway', 'tgw_attachment', 'vpc_peering'])

const region = `region:${ACCOUNT}:${REGION}`
const services = `services:${ACCOUNT}:${REGION}`
const vpc = `vpc:${ACCOUNT}:${REGION}:${VPC}`
const az = (zone: string) => `az:${ACCOUNT}:${REGION}:${VPC}:${zone}`
const subnet = (zone: string, type: SubnetType) => `subnet:${ACCOUNT}:${REGION}:subnet-0a1${type}${zone.slice(-1)}`
const SUBNET_LABEL: Record<SubnetType, string> = {
  public: 'Public subnet',
  private: 'Private subnet',
  isolated: 'Isolated subnet',
  unknown: "Subnet (couldn't check type)",
}

/** The server's keys for the demo's fixed lines (couldnt_see.py). */
const FIXED_KEY: Record<string, string> = {
  'Lambda VPC placement': 'lambda_vpc',
  'CloudFront origins and API Gateway integrations': 'origins',
  'Actual traffic between resources': 'traffic',
}

/** Micro-dollars, so the demo's identity is exact (as the server's Decimal is). */
const micro = (usd: string) => Math.round(Number(usd) * 1e6)
const usd = (m: number) => (m / 1e6).toFixed(6)

export function demoDiagram(
  connectionId: string,
  estate: DemoGroups,
  groupId: string,
  currency: string,
  rate: number | undefined,
  now = Date.now(),
): Diagram {
  const g = demoDetail(estate, groupId)
  const costs = demoApplicationCosts(estate, groupId, now, currency, rate)
  const account = demoMapCosts(connectionId, estate, currency, rate, now)
  const lines = new Map(costs.lines.map((l) => [l.nodeId, l]))
  const live = estate.groups.filter((x) => x.status !== 'rejected' && x.mergedInto === null)

  const boxes = new Map<string, DiagramBox>()
  const box = (b: DiagramBox) => boxes.set(b.boxId, b)
  box({ boxId: 'cloud', kind: 'aws_cloud', label: 'AWS Cloud', parent: null, subnetType: null })
  box({ boxId: 'internet', kind: 'internet', label: 'Internet', parent: null, subnetType: null })
  box({ boxId: region, kind: 'region', label: REGION, parent: 'cloud', subnetType: null })

  const nodes: DiagramNode[] = []
  for (const m of g.members) {
    let boxId: string
    let spansAzs = 0
    if (REGION_SERVICES.has(m.kind)) {
      box({ boxId: services, kind: 'region_services', label: 'Region services', parent: region, subnetType: null })
      boxId = services
    } else {
      box({ boxId: vpc, kind: 'vpc', label: 'demo-vpc', parent: region, subnetType: null })
      if (VPC_EDGE.has(m.kind) || m.az === null) {
        boxId = vpc
        spansAzs = m.az === null && !VPC_EDGE.has(m.kind) ? 2 : 0
      } else {
        box({ boxId: az(m.az), kind: 'az', label: m.az, parent: vpc, subnetType: null })
        const type = m.subnetType ?? 'unknown'
        boxId = subnet(m.az, type)
        box({
          boxId,
          kind: 'subnet',
          label: `${SUBNET_LABEL[type]} · ${type}-${m.az.slice(-1)}`,
          parent: az(m.az),
          subnetType: type === 'unknown' ? null : type,
        })
      }
    }
    const line = lines.get(m.nodeId)
    const possible = m.confidence === 'low'
    const users = live.filter((x) => x.members.some((y) => y.nodeId === m.nodeId)).length
    nodes.push({
      nodeId: m.nodeId,
      kind: m.kind,
      label: m.name ?? m.shortId,
      shortId: m.shortId,
      boxId,
      role: m.role,
      shared: m.role === 'shared_use' || users > 1,
      possible,
      spansAzs,
      asg: null,
      standbyAz: null,
      nodeCostUsd: line?.nodeCostUsd ?? null,
      allocatedUsd: line && !possible ? line.allocatedUsd : null,
      share: line?.share ?? null,
      rule: line?.rule ?? null,
      note: line?.note ?? null,
      source: line?.source ?? null,
    })
  }

  const ids = new Set(nodes.map((n) => n.nodeId))
  const edges: DiagramEdge[] = g.edges
    .filter((e) => ids.has(e.src) && ids.has(e.dst))
    .map((e) => ({ src: e.src, dst: e.dst, kind: e.kind, provenance: e.provenance, confidence: e.confidence, via: e.kind === 'targets' ? ['target_group'] : [] }))
  const of = (kind: string) => nodes.filter((n) => n.kind === kind)
  // As the server collapses them: the Internet to an internet-facing load balancer; a disk to
  // its server; private subnets to the NAT gateway their route table points at.
  for (const lb of of('alb')) edges.push({ src: 'internet', dst: lb.nodeId, kind: 'routes_to', provenance: 'derived', confidence: null, via: [] })
  for (const line of costs.lines) {
    for (const vol of line.children) {
      if (ids.has(vol.nodeId) && ids.has(line.nodeId)) {
        edges.push({ src: vol.nodeId, dst: line.nodeId, kind: 'attached', provenance: 'config', confidence: null, via: [] })
      }
    }
  }
  for (const nat of of('nat_gateway')) {
    for (const b of boxes.values()) {
      if (b.kind === 'subnet' && b.subnetType === 'private') {
        edges.push({ src: b.boxId, dst: nat.nodeId, kind: 'routes_to', provenance: 'config', confidence: null, via: ['route_table'] })
      }
    }
  }

  // A rejected group is not costed: no money anywhere, as the server's "none".
  const costed = g.status !== 'rejected'
  if (!costed) for (const n of nodes) Object.assign(n, { nodeCostUsd: null, allocatedUsd: null, share: null, rule: null, note: null, source: null })
  const total = micro(costs.costUsd)
  const drawn = nodes.reduce((s, n) => s + (n.allocatedUsd === null ? 0 : micro(n.allocatedUsd)), 0)
  const dataTransfer = account.dataTransferNotTied.reduce((s, x) => s + micro(x.costUsd), 0)
  // As the server (diagram_routes._share_out): the drawn resources, the members not drawn and
  // the rounding part shared out with the total; boxes and "shared" sum the shared-out figures.
  const rateText = rate === undefined ? null : String(rate)
  const counted = nodes.filter((n) => costed && !n.possible && n.allocatedUsd !== null)
  const shares = demoParts([...counted.map((n) => n.allocatedUsd!), usd(0), usd(total - drawn)], usd(total), currency, rateText)
  const boxSums = new Map<string, Dec>()
  let sharedSum = parseDec('0')
  counted.forEach((n, i) => {
    const part = shares.rows[i]!
    n.allocatedShown = part
    n.nodeCostShown = demoCostShown(n.nodeCostUsd!, currency, rateText)
    const amount = parseDec(part.amount)
    if (n.shared) sharedSum = addDec(sharedSum, amount)
    for (let at: string | null | undefined = n.boxId; at; at = boxes.get(at)?.parent) {
      boxSums.set(at, addDec(boxSums.get(at) ?? parseDec('0'), amount))
    }
  })
  const sumShown = (d: Dec): Shown => ({ ...shares.total, amount: decText(roundHalfEven(d, minorDigits(shares.total.currency))) })
  const couldntSee: CouldntSee[] = [
    ...g.couldntSee.map((l) => ({ key: FIXED_KEY[l.item] ?? 'traffic', costUsd: null, link: null, ...l })),
    ...nodes
      .filter((n) => n.kind === 'nat_gateway')
      .map((n) => ({
        key: 'nat_estimate',
        item: 'NAT gateway traffic split is an estimate',
        detail: `${n.label}: no AWS cost allocation policy, so its traffic is split by estimate.`,
        costUsd: null,
        link: 'split_data' as const,
      })),
    {
      key: 'data_transfer',
      item: 'Data transfer not tied to a resource',
      detail: 'Across this account, shown as a total, not shared out.',
      costUsd: usd(dataTransfer),
      costShown: demoCostShown(usd(dataTransfer), currency, rateText),
      link: null,
    },
    ...(nodes.some((n) => n.possible)
      ? [
          {
            key: 'possible_uses',
            item: 'Possible uses not counted',
            detail: 'Only a security group that allows itself links them, so no cost is added.',
            costUsd: null,
            link: null,
          },
        ]
      : []),
  ]
  return {
    groupId,
    connectionId,
    snapshotId: `${connectionId.slice(0, 8)}-0000-4000-8000-000000000001`,
    name: g.name,
    status: g.status,
    diagramVersion: 'd2',
    snapshotAt: new Date(now - 3 * 3_600_000 + 48_000).toISOString(),
    costState: costed ? 'ready' : 'none',
    period: account.period,
    fx: account.fx,
    fxMissing: account.fxMissing,
    totalUsd: costed ? usd(total) : null,
    notDrawnUsd: costed ? usd(0) : null,
    // What per-line rounding leaves, as the server reports it (total - drawn - not drawn).
    roundingUsd: costed ? usd(total - drawn) : null,
    notTiedUsd: costed ? usd(dataTransfer) : null,
    notTiedBreakdown: account.notTied,
    totalShown: costed ? shares.total : null,
    notDrawnShown: costed ? shares.rows[counted.length]! : null,
    roundingShown: costed ? shares.rows[counted.length + 1]! : null,
    notTiedShown: costed ? demoCostShown(usd(dataTransfer), currency, rateText) : null,
    sharedShown: costed ? sumShown(sharedSum) : null,
    boxShown: costed ? Object.fromEntries([...boxSums].map(([id, d]) => [id, sumShown(d)])) : {},
    icons: 'aws',
    iconSet: '2026-07-31',
    boxes: [...boxes.values()],
    nodes,
    edges,
    truncated: false,
    couldntSee,
  }
}
