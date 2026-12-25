// Canned application costs for the demo (DemoApi), worked out from the demo's groups the way the
// server does it (apps/api costmap/allocation.py, rules a1): one application on a resource is
// "own"; a shared NAT gateway is split by running network interfaces (an estimate); a load
// balancer by requests; anything else evenly; a low-confidence use is "possible" and gets
// nothing; the Shared group keeps what no application takes. The parts add up to the total.

import { ApiError } from './types'
import type { ApplicationCosts, CostLine, MapCosts, SplitData, SplitInput, SplitRule, SplitSaved } from './costmap'
import type { DemoGroups } from './demoCostmap'
import { demoCostShown, demoParts } from './demoMoney'

type Group = DemoGroups['groups'][number]

const ACCOUNT = '210987654321'
const REGION = 'eu-west-1'
const nid = (native: string) => `${ACCOUNT}:${REGION}:${native}`
const UNIT = 100_000 // shares have 5 decimal places

/** What each demo resource cost over the period, by usage group (USD). */
const NODE_COST: Record<string, Record<string, number>> = {
  'alb-shop': { compute: 18.6, data_processing: 4.2 },
  'i-0a1shopweb000001': { compute: 61.32, data_transfer: 2.1 },
  'i-0a1shopweb000002': { compute: 61.32 },
  'vol-0a1shopweb0001': { storage: 8 },
  'shop-db': { compute: 98.55, storage: 11.5 },
  'nat-0a1shop000001': { compute: 32.85, data_processing: 14.4 },
  'i-0a1reports00001': { compute: 30.66 },
  'vol-0a1reports0001': { storage: 4 },
  'reports-queue': { requests: 0.4 },
  'orders-api': { compute: 3.2, requests: 0.6 },
  'orders-table': { storage: 1.25, requests: 6.1 },
  'i-0a1shared000db1': { compute: 49.28, storage: 5.75 },
  'i-0a1bastion00001': { compute: 7.59 },
  'logs-archive': { storage: 2.3, requests: 0.2 },
  'vol-0a1spare00001': { storage: 3.2 },
}

/** EBS volumes attached to an instance (the map's "attached" edges). */
const ATTACHED: Record<string, string> = {
  'vol-0a1shopweb0001': 'i-0a1shopweb000001',
  'vol-0a1reports0001': 'i-0a1reports00001',
}

/** Running network interfaces per application in subnets routed to the NAT gateway. */
const ENIS: Record<string, number> = { 'shop-prod': 3, reports: 1 }

const DATA_TRANSFER_NOT_TIED = 6.42
const NOT_TIED: [string, number][] = [
  ['Credit', -25],
  ['Tax', 41.27],
]
const NOT_DISCOVERED = [
  { service: 'AmazonCloudFront', resourceId: 'E2DEMO0CLOUDFRNT', label: 'E2DEMO0CLOUDFRNT', cost: 140 },
  { service: 'AmazonEC2', resourceId: 'i-0a1gone00000001', label: 'i-0a1gone00000001', cost: 22.4 },
]

const usd = (n: number) => (Math.round(n * 1e6) / 1e6).toFixed(6)
const sum = (xs: number[]) => xs.reduce((a, b) => a + b, 0)
const nodeTotal = (native: string) => sum(Object.values(NODE_COST[native] ?? {}))
const native = (nodeId: string) => nodeId.slice(`${ACCOUNT}:${REGION}:`.length)

interface Row {
  group: Group
  nodeId: string
  kind: string
  name: string
  role: 'member' | 'shared_use'
  low: boolean
}

interface Split {
  share: number
  rule: SplitRule
  note: string
}

/** Groups whose resources count: not rejected, not merged away. */
const counted = (g: Group) => g.status !== 'rejected' && g.mergedInto === null

function rowsByNode(estate: DemoGroups): Map<string, Row[]> {
  const out = new Map<string, Row[]>()
  for (const g of estate.groups.filter(counted)) {
    for (const m of g.members) {
      const rows = out.get(m.nodeId) ?? []
      rows.push({ group: g, nodeId: m.nodeId, kind: m.kind, name: m.name ?? m.shortId, role: m.role, low: m.confidence === 'low' })
      out.set(m.nodeId, rows)
    }
  }
  return out
}

/** The applications a node's cost is split between (allocation.users_of). */
function usersOf(rows: Row[]): string[] {
  return [
    ...new Set([
      ...rows.filter((r) => r.role === 'shared_use' && !r.low).map((r) => r.group.id),
      ...rows.filter((r) => r.role === 'member' && !r.group.shared).map((r) => r.group.id),
    ]),
  ].sort()
}

/** Largest remainder to 5 places, so a node's shares add up to exactly 1. */
function quantise(weights: Map<string, number>): Map<string, number> {
  const total = sum([...weights.values()])
  const raw = [...weights].map(([k, w]) => [k, total > 0 ? (w / total) * UNIT : 0] as const)
  const floor = new Map(raw.map(([k, v]) => [k, Math.floor(v)]))
  let left = UNIT - sum([...floor.values()])
  for (const [k] of [...raw].sort((a, b) => b[1] - Math.floor(b[1]) - (a[1] - Math.floor(a[1])) || (a[0] < b[0] ? -1 : 1))) {
    if (left <= 0) break
    floor.set(k, floor.get(k)! + 1)
    left -= 1
  }
  return new Map([...floor].map(([k, v]) => [k, v / UNIT]))
}

/** Every counted membership's share, rule and note, and the overrides that no longer fit. */
function splits(estate: DemoGroups): { byNode: Map<string, Map<string, Split>>; stale: string[] } {
  const byNode = new Map<string, Map<string, Split>>()
  const stale: string[] = []
  for (const [nodeId, rows] of rowsByNode(estate)) {
    const users = usersOf(rows)
    const holder = rows.find((r) => r.role === 'member' && r.group.shared)?.group.id
    const weights = new Map<string, number>()
    let rule: SplitRule = 'own'
    let note = 'only this application'
    const notes = new Map<string, string>()
    const shared = rows.some((r) => r.role === 'shared_use' && !r.low)
    const override = estate.splits?.[nodeId]
    const kind = rows[0]!.kind
    if (!shared) {
      for (const u of users) weights.set(u, 1 / users.length)
    } else if (override?.mode === 'custom' && sameSet(Object.keys(override.shares), users)) {
      rule = 'custom'
      note = 'set by your team'
      for (const u of users) weights.set(u, Number(override.shares[u]))
    } else {
      if (override?.mode === 'custom') stale.push(nodeId)
      if (kind === 'nat_gateway') {
        rule = 'nat_enis'
        const everyone = sum(users.map((u) => ENIS[nameOf(estate, u)] ?? 0))
        for (const u of users) {
          const n = ENIS[nameOf(estate, u)] ?? 0
          weights.set(u, everyone ? n / everyone : 1 / users.length)
          notes.set(u, `estimate: ${n} of ${everyone} running network interfaces in subnets that use this NAT gateway`)
        }
      } else {
        rule = 'even'
        note = `split evenly between ${users.length} applications`
        for (const u of users) weights.set(u, 1 / users.length)
      }
    }
    if (holder && !weights.has(holder)) weights.set(holder, Math.max(0, 1 - sum([...weights.values()])))
    if (sum([...weights.values()]) <= 0) for (const r of rows) if (!r.low) weights.set(r.group.id, 1)
    const shares = quantise(weights)
    const out = new Map<string, Split>()
    for (const r of rows) {
      if (!shares.has(r.group.id)) {
        out.set(r.group.id, { share: 0, rule: 'excluded_low_confidence', note: 'possible use; not counted in the split' })
      } else if (r.role === 'member' && r.group.id === holder) {
        out.set(r.group.id, {
          share: shares.get(r.group.id)!,
          rule: 'unallocated',
          note: users.length ? "network interfaces we couldn't tie to an application" : 'not used by a confirmed or suggested application',
        })
      } else {
        out.set(r.group.id, { share: shares.get(r.group.id)!, rule, note: notes.get(r.group.id) ?? note })
      }
    }
    byNode.set(nodeId, out)
  }
  return { byNode, stale }
}

const sameSet = (a: string[], b: string[]) => a.length === b.length && a.every((x) => b.includes(x))
const nameOf = (estate: DemoGroups, id: string) => estate.groups.find((g) => g.id === id)?.name ?? ''

/** The demo's period: the last 30 complete days, the newest bill day being yesterday. */
export function demoPeriod(now = Date.now()) {
  const day = (offset: number) => new Date(now - offset * 86_400_000).toISOString().slice(0, 10)
  return { start: day(31), through: day(2), days: 30 }
}

export function demoMapCosts(connectionId: string, estate: DemoGroups, currency: string, rate: number | undefined, now = Date.now()): MapCosts {
  const { byNode } = splits(estate)
  const apps = new Map<string, { cost: number; shared: number }>()
  const sharedGroups = new Map<string, number>()
  let notIn = 0
  for (const [native_, cost] of Object.entries(NODE_COST)) {
    const total = sum(Object.values(cost))
    const shares = byNode.get(nid(native_))
    if (!shares) {
      notIn += total
      continue
    }
    for (const [groupId, s] of shares) {
      const g = estate.groups.find((x) => x.id === groupId)!
      const part = total * s.share
      if (g.shared) sharedGroups.set(groupId, (sharedGroups.get(groupId) ?? 0) + part)
      else {
        const a = apps.get(groupId) ?? { cost: 0, shared: 0 }
        a.cost += part
        if (s.rule !== 'own') a.shared += part
        apps.set(groupId, a)
      }
    }
  }
  for (const g of estate.groups.filter((x) => counted(x) && !x.shared)) if (!apps.has(g.id)) apps.set(g.id, { cost: 0, shared: 0 })
  const notDiscovered = sum(NOT_DISCOVERED.map((n) => n.cost))
  const total = sum(Object.values(NODE_COST).map((c) => sum(Object.values(c)))) + DATA_TRANSFER_NOT_TIED + sum(NOT_TIED.map(([, c]) => c)) + notDiscovered
  const large = Math.max(100, 0.01 * Math.abs(total))
  // As the server (costmap/local.py): each amount at the period's rate (the demo has one),
  // rounded once; "Where the money goes" shared out with its total.
  const rateText = rate === undefined ? null : String(rate)
  const shown = (x: number) => demoCostShown(usd(x), currency, rateText)
  const keyed: [string, number][] = [
    ['applications', sum([...apps.values()].map((a) => a.cost))],
    ['shared', sum([...sharedGroups.values()])],
    ['not-in-application', notIn],
    ['data-transfer', DATA_TRANSFER_NOT_TIED],
    ...NOT_TIED.map(([category, c]): [string, number] => [`not-tied-${category}`, c]),
    ['not-found', notDiscovered],
  ]
  const parts = demoParts(
    keyed.map(([, x]) => usd(x)),
    usd(total),
    currency,
    rateText,
  )
  return {
    connectionId,
    snapshotId: `${connectionId.slice(0, 8)}-0000-4000-8000-000000000001`,
    state: 'ready',
    period: demoPeriod(now),
    totalUsd: usd(total),
    totalShown: parts.total,
    summary: keyed.map(([key], i) => ({ key, shown: parts.rows[i]! })),
    notInApplicationShown: shown(notIn),
    reconciled: true,
    fx: currency === 'USD' ? { currency: 'USD', rate: '1', estimated: false, basis: 'official' } : rate ? { currency, rate: String(rate), estimated: false, basis: 'official' } : null,
    fxMissing: currency !== 'USD' && !rate,
    applications: [...apps].map(([groupId, a]) => ({
      groupId,
      costUsd: usd(a.cost),
      sharedInUsd: usd(a.shared),
      costShown: shown(a.cost),
      sharedInShown: shown(a.shared),
    })),
    shared: [...sharedGroups].map(([groupId, c]) => ({ groupId, costUsd: usd(c), costShown: shown(c) })),
    notInApplicationUsd: usd(notIn),
    dataTransferNotTied: [
      { accountId: ACCOUNT, region: REGION, costUsd: usd(DATA_TRANSFER_NOT_TIED), costShown: shown(DATA_TRANSFER_NOT_TIED) },
    ],
    notTied: NOT_TIED.map(([category, c]) => ({ category, costUsd: usd(c), costShown: shown(c) })),
    costedNotDiscovered: {
      totalUsd: usd(notDiscovered),
      totalShown: shown(notDiscovered),
      count: NOT_DISCOVERED.length,
      top: NOT_DISCOVERED.map((n) => ({
        accountId: ACCOUNT,
        region: REGION,
        service: n.service,
        resourceId: n.resourceId,
        label: n.label,
        costUsd: usd(n.cost),
        costShown: shown(n.cost),
        large: n.cost >= large,
      })),
      byService: NOT_DISCOVERED.map((n) => ({ service: n.service, count: 1, costUsd: usd(n.cost), costShown: shown(n.cost) })),
    },
    split: { state: 'off', containersSince: null, networkingSince: null },
    joinStats: { byRule: { arn: 2, native_id: 13, none: 1 }, byServiceUnmatched: { AmazonCloudFront: 1, AmazonEC2: 1 }, dataTransferWithId: 2, ambiguous: 0, clamped: 0 },
  }
}

export function demoApplicationCosts(
  estate: DemoGroups,
  groupId: string,
  now = Date.now(),
  currency = 'USD',
  rate: number | undefined = 1,
): ApplicationCosts {
  const rateText = rate === undefined ? null : String(rate)
  const shown = (x: string) => demoCostShown(x, currency, rateText)
  const g = estate.groups.find((x) => x.id === groupId)
  if (!g) throw new ApiError(404, 'Group not found')
  const { byNode, stale } = splits(estate)
  const rows = counted(g) ? g.members : []
  const lines: CostLine[] = rows.map((m) => {
    const n = native(m.nodeId)
    const byGroup = Object.fromEntries(Object.entries(NODE_COST[n] ?? {}).map(([k, v]) => [k, usd(v)]))
    const total = nodeTotal(n)
    const s = byNode.get(m.nodeId)?.get(groupId) ?? { share: 1, rule: 'own' as const, note: 'only this application' }
    return {
      nodeId: m.nodeId,
      kind: m.kind,
      name: m.name ?? m.shortId,
      shortId: m.shortId,
      role: m.role,
      share: s.share.toFixed(5),
      rule: s.rule,
      note: s.note,
      nodeCostUsd: usd(total),
      allocatedUsd: usd(total * s.share),
      nodeCostShown: shown(usd(total)),
      allocatedShown: shown(usd(total * s.share)),
      byGroup,
      source: 'bill',
      children: Object.entries(ATTACHED)
        .filter(([, parent]) => parent === n)
        .map(([vol]) => ({
          nodeId: nid(vol),
          kind: 'ebs_volume',
          name: `${vol}`,
          costUsd: usd(nodeTotal(vol)),
          costShown: shown(usd(nodeTotal(vol))),
        })),
      overrideVersion: estate.splits?.[m.nodeId]?.version ?? 0,
      users: splittable(rowsByNode(estate).get(m.nodeId) ?? [])
        ? usersOf(rowsByNode(estate).get(m.nodeId)!).map((u) => ({
            groupId: u,
            share: (byNode.get(m.nodeId)?.get(u)?.share ?? 0).toFixed(5),
          }))
        : [],
    }
  })
  const kindOrder = (l: CostLine) => `${l.role === 'member' ? 0 : 1}${l.kind}${l.nodeId}`
  lines.sort((a, b) => (kindOrder(a) < kindOrder(b) ? -1 : 1))
  const nat = lines.filter((l) => l.kind === 'nat_gateway').map((l) => `${l.name}: traffic split is an estimate (no AWS cost allocation policy)`)
  return {
    groupId,
    connectionId: g.connectionId,
    snapshotId: `${g.connectionId.slice(0, 8)}-0000-4000-8000-000000000001`,
    costUsd: usd(sum(lines.map((l) => Number(l.allocatedUsd)))),
    costShown: shown(usd(sum(lines.map((l) => Number(l.allocatedUsd))))),
    period: demoPeriod(now),
    lines,
    couldNotSplit: nat,
    overridesOutOfDate: stale.filter((n) => lines.some((l) => l.nodeId === n)),
    truncated: false,
  }
}

const splittable = (rows: Row[]) => rows.some((r) => r.role === 'shared_use' && !r.low)

/** PUT …/splits: as the server (version check, the same applications, shares adding up to 1). */
export function demoPutSplit(estate: DemoGroups, nodeId: string, body: SplitInput): SplitSaved {
  const rows = rowsByNode(estate).get(nodeId)
  if (!rows) throw new ApiError(404, 'Resource not found')
  const stored = (estate.splits ??= {})
  if (body.version !== (stored[nodeId]?.version ?? 0)) throw new ApiError(409, 'This split changed. Reload to see the latest.')
  if (body.mode === 'custom') {
    if (!splittable(rows)) throw new ApiError(409, 'Only a resource used by more than one application can be split.')
    const shares = Object.fromEntries((body.shares ?? []).map((s) => [s.groupId, Number(s.share).toFixed(5)]))
    if (!sameSet(Object.keys(shares), usersOf(rows))) {
      throw new ApiError(409, 'The applications using this resource changed. Reload and split it again.')
    }
    if (Math.round(sum(Object.values(shares).map((v) => Number(v) * UNIT))) !== UNIT) {
      throw new ApiError(422, 'The shares must add up to 1.')
    }
    stored[nodeId] = { version: (stored[nodeId]?.version ?? 0) + 1, mode: 'custom', shares }
  } else if (stored[nodeId]) {
    stored[nodeId] = { version: stored[nodeId].version + 1, mode: 'rule', shares: {} }
  }
  const total = nodeTotal(native(nodeId))
  const now = splits(estate).byNode.get(nodeId) ?? new Map<string, Split>()
  return {
    nodeId,
    version: stored[nodeId]?.version ?? 0,
    mode: body.mode,
    shares: [...now].map(([groupId, s]) => ({ groupId, share: s.share.toFixed(5), rule: s.rule, note: s.note, allocatedUsd: usd(total * s.share) })),
  }
}

/** The demo's split cost data: offered, not turned on (an admin sees the stack fields). */
export function demoSplitData(connectionId: string, admin: boolean, stackVersion: string | null, templateBase: string): SplitData {
  const out: SplitData = { connectionId, offer: true, state: 'off', natTemplateUrl: `${templateBase}/nat-cost-allocation.yaml` }
  if (admin) {
    out.stackUpdateUrl =
      'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/update/template?stackId=cloudoptics-access&templateURL=' +
      encodeURIComponent(`${templateBase}/cloudoptics-access.yaml`)
    out.stackVersion = stackVersion
    out.needsTemplate = stackVersion !== '2.2.0'
  }
  return out
}
