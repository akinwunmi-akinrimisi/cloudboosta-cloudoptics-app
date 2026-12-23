// Canned application-map answers for the demo (DemoApi). Nothing here talks to the server.

import type { GroupAnswersDeploy } from './deploy'
import { ApiError, type Connection } from './types'
import type {
  AnswersInput,
  ConnectionGroups,
  CouldntSee,
  GroupAction,
  GroupAnswers,
  GroupCreate,
  GroupDetail,
  GroupEdit,
  GroupMember,
  MapCoverage,
  MapUpdate,
} from './costmap'

/** The Update stack page AWS would open, for the demo's "Update AWS setup". */
export const DEMO_MAP_UPDATE: MapUpdate = {
  updateUrl: 'https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks',
  link: 'stack_update',
  parameter: 'EnableApplicationMap',
  value: 'true',
}

/** What one demo AWS connection's map looks like: a finished discovery once the map is on. */
export function demoCoverage(c: Connection, now = Date.now()): MapCoverage {
  const access = c.mapAccess ?? 'off'
  const checkedAt = new Date(now - 3 * 3_600_000).toISOString()
  if (access !== 'on') {
    return { connectionId: c.id, mapAccess: access, mapCheckedAt: access === 'off' ? null : checkedAt, lastRun: null, latest: null }
  }
  const started = new Date(now - 3 * 3_600_000).toISOString()
  const finished = new Date(now - 3 * 3_600_000 + 48_000).toISOString()
  return {
    connectionId: c.id,
    mapAccess: 'on',
    mapCheckedAt: checkedAt,
    lastRun: { status: 'partial', startedAt: started, finishedAt: finished },
    latest: {
      snapshotId: `${c.id.slice(0, 8)}-0000-4000-8000-000000000001`,
      status: 'partial',
      startedAt: started,
      finishedAt: finished,
      regions: ['us-east-1', 'eu-west-1'],
      nodeCount: 29,
      countsByKind: {
        ec2_instance: 14,
        rds_instance: 3,
        alb: 1,
        nlb: 1,
        s3_bucket: 6,
        sqs_queue: 4,
      },
      couldntSee: [
        { item: 'Lambda functions', detail: '12 Lambda functions we don\'t draw yet' },
        { item: 'Lambda VPC placement', detail: 'Not read, because these settings can hold secrets.' },
        {
          item: 'CloudFront origins and API Gateway integrations',
          detail: 'Not read, because these settings can hold secrets.',
        },
        { item: 'SNS subscribers', detail: 'Not offered, because subscribers can be personal data.' },
        {
          item: 'Actual traffic between resources',
          detail: 'Needs VPC Flow Logs, which Cloudoptics does not ask for yet.',
        },
      ],
    },
  }
}

// --- Application groups (stage 2) ----------------------------------------------------------
// A small estate per AWS connection: two suggestions to review, one confirmed application with
// its four questions answered, one shared group, and resources not in an application. The
// demo keeps the server's rules where a screen depends on them: versions (409 when stale),
// which status allows which action, shared groups read-only, and merges marking the others.

type Member = GroupMember
type Stored = Omit<GroupDetail, 'memberCount' | 'newSinceConfirmed' | 'goneSinceConfirmed' | 'answered' | 'current'> & {
  baseline: string[]
}

export interface DemoGroups {
  groups: Stored[]
  /** Resources not in an application. */
  loose: GroupDetail['addable']
  /** Custom splits of shared resources, by node id (stage 3; the demo's map_split_override). */
  /** As map_split_override: a reset keeps the entry in mode 'rule' so its version keeps counting. */
  splits?: Record<string, { version: number; mode: 'custom' | 'rule'; shares: Record<string, string> }>
}

const ACCOUNT = '210987654321'
const REGION = 'eu-west-1'
const CHANGED = 'This group changed. Reload to see the latest.'

const nid = (native: string) => `${ACCOUNT}:${REGION}:${native}`
const FIXED_LINES: CouldntSee[] = [
  { item: 'Lambda VPC placement', detail: 'Not read, because these settings can hold secrets.' },
  {
    item: 'CloudFront origins and API Gateway integrations',
    detail: 'Not read, because these settings can hold secrets.',
  },
  { item: 'Actual traffic between resources', detail: 'Needs VPC Flow Logs, which Cloudoptics does not ask for yet.' },
]

function member(native: string, kind: string, name: string, reason: string, over: Partial<Member> = {}): Member {
  return {
    nodeId: nid(native),
    kind,
    name,
    shortId: native,
    region: REGION,
    az: 'eu-west-1a',
    subnetType: 'private',
    role: 'member',
    reason,
    confidence: null,
    newSinceConfirmed: false,
    alsoMatches: [],
    ...over,
  }
}

function blank(id: string, connectionId: string, over: Partial<Stored>): Stored {
  return {
    id,
    connectionId,
    name: '',
    suggestedName: null,
    signal: 'component',
    status: 'suggested',
    shared: false,
    edited: false,
    version: 1,
    mergedInto: null,
    source: null,
    confirmedAt: null,
    confirmedWithoutEdit: null,
    include: [],
    exclude: [],
    members: [],
    truncated: false,
    edges: [],
    linked: [],
    answers: null,
    couldntSee: FIXED_LINES,
    addable: [],
    addableTruncated: false,
    baseline: [],
    ...over,
  }
}

/** The demo estate of one connection, made the first time its applications are read. */
export function demoGroups(connectionId: string, now = Date.now()): DemoGroups {
  const id = (n: number) => `${connectionId.slice(0, 8)}-0000-4000-8000-0000000000${String(n).padStart(2, '0')}`
  const db = member('shop-db', 'rds_instance', 'shop-db', 'stack shop-prod', { subnetType: 'isolated' })
  const shop = blank(id(1), connectionId, {
    name: 'shop-prod',
    suggestedName: 'shop-prod',
    signal: 'stack',
    source: 'shop-prod',
    members: [
      member('alb-shop', 'alb', 'shop-alb', 'stack shop-prod', { subnetType: 'public', az: null }),
      member('i-0a1shopweb000001', 'ec2_instance', 'shop-web-1', 'stack shop-prod'),
      member('i-0a1shopweb000002', 'ec2_instance', 'shop-web-2', 'stack shop-prod', { az: 'eu-west-1b' }),
      member('vol-0a1shopweb0001', 'ebs_volume', 'shop-web-1-data', 'attached to shop-web-1'),
      db,
      member('i-0a1shared000db1', 'rds_instance', 'shared-db', 'uses shared Database shared-db', {
        role: 'shared_use',
        confidence: 'medium',
        subnetType: 'isolated',
      }),
      member('nat-0a1shop000001', 'nat_gateway', 'shop-nat', 'its private subnets route through shop-nat', {
        role: 'shared_use',
        subnetType: 'public',
      }),
    ],
    edges: [
      { src: nid('alb-shop'), dst: nid('i-0a1shopweb000001'), kind: 'targets', provenance: 'config', confidence: null, evidence: 'elasticloadbalancing:DescribeTargetHealth' },
      { src: nid('alb-shop'), dst: nid('i-0a1shopweb000002'), kind: 'targets', provenance: 'config', confidence: null, evidence: 'elasticloadbalancing:DescribeTargetHealth' },
      { src: nid('i-0a1shopweb000001'), dst: nid('shop-db'), kind: 'uses', provenance: 'inferred', confidence: 'medium', evidence: 'inferred:default-port(postgres)' },
    ],
  })
  const reports = blank(id(2), connectionId, {
    name: 'reports',
    suggestedName: 'reports',
    signal: 'component',
    source: 'reports-worker-1',
    members: [
      member('i-0a1reports00001', 'ec2_instance', 'reports-worker-1', 'connected to Instance reports-worker-1'),
      member('vol-0a1reports0001', 'ebs_volume', 'reports-data', 'attached to reports-worker-1'),
      member('reports-queue', 'sqs_queue', 'reports-queue', 'connected to Instance reports-worker-1', { subnetType: null, az: null }),
      member('i-0a1shared000db1', 'rds_instance', 'shared-db', 'uses shared Database shared-db', {
        role: 'shared_use',
        confidence: 'medium',
        subnetType: 'isolated',
      }),
      member('nat-0a1shop000001', 'nat_gateway', 'shop-nat', 'its private subnets route through shop-nat', {
        role: 'shared_use',
        subnetType: 'public',
      }),
    ],
  })
  const orders = blank(id(3), connectionId, {
    name: 'Orders',
    suggestedName: 'orders (prod)',
    signal: 'tag',
    status: 'confirmed',
    edited: true,
    version: 3,
    source: 'app=orders, env=prod',
    confirmedAt: new Date(now - 5 * 86_400_000).toISOString(),
    confirmedWithoutEdit: false,
    members: [
      member('orders-api', 'lambda', 'orders-api', 'tag app=orders, env=prod', { subnetType: null, az: null }),
      member('orders-table', 'dynamodb_table', 'orders', 'tag app=orders, env=prod', { subnetType: null, az: null }),
      member('orders-dlq', 'sqs_queue', 'orders-dlq', 'tag app=orders, env=prod', { subnetType: null, az: null }),
      member('i-0a1shared000db1', 'rds_instance', 'shared-db', 'uses shared Database shared-db', {
        role: 'shared_use',
        confidence: 'low',
        subnetType: 'isolated',
      }),
    ],
    linked: [{ id: id(9), name: 'orders (dev)', env: 'dev' }],
    answers: {
      live: 'live',
      downtime: 'hours',
      sensitivity: 'payment_or_health',
      busiest: 'business_hours',
      busiestTz: 'Europe/London',
      complete: true,
      answeredAt: new Date(now - 4 * 86_400_000).toISOString(),
      // Questions 5 and 6 (the demo has deployment advice): answered once, one still open.
      replaceable: 'yes',
      firstRequestDelay: null,
    } as GroupAnswers,
  })
  orders.baseline = orders.members.filter((m) => m.role === 'member' && m.nodeId !== nid('orders-dlq')).map((m) => m.nodeId)
  const shared = blank(id(4), connectionId, {
    name: 'Shared – vpc-0a1demo000001',
    suggestedName: 'Shared – vpc-0a1demo000001',
    signal: 'shared',
    status: 'confirmed',
    shared: true,
    source: null,
    confirmedAt: new Date(now - 6 * 86_400_000).toISOString(),
    members: [
      member('i-0a1shared000db1', 'rds_instance', 'shared-db', 'used by 2 applications', { subnetType: 'isolated' }),
      member('igw-0a1demo000001', 'igw', 'main-igw', 'used by 2 applications', { subnetType: null, az: null }),
      member('nat-0a1shop000001', 'nat_gateway', 'shop-nat', 'used by 2 applications', { subnetType: 'public' }),
    ],
  })
  return {
    groups: [shop, reports, orders, shared],
    loose: [
      { nodeId: nid('i-0a1bastion00001'), kind: 'ec2_instance', name: 'bastion', shortId: 'i-0a1bastion00001', region: REGION },
      { nodeId: nid('logs-archive'), kind: 's3_bucket', name: 'logs-archive', shortId: 'logs-archive', region: REGION },
      { nodeId: nid('vol-0a1spare00001'), kind: 'ebs_volume', name: null, shortId: 'vol-0a1spare00001', region: REGION },
    ],
  }
}

function view(g: Stored, estate: DemoGroups): GroupDetail {
  const held = g.status === 'rejected' ? [] : g.members
  const ids = held.filter((m) => m.role === 'member').map((m) => m.nodeId)
  const confirmed = g.status === 'confirmed' && !g.shared
  const baseline = new Set(g.baseline)
  const { baseline: _b, ...rest } = g
  return {
    ...rest,
    members: held.map((m) => ({ ...m, newSinceConfirmed: confirmed && m.role === 'member' && !baseline.has(m.nodeId) })),
    memberCount: ids.length,
    newSinceConfirmed: confirmed ? ids.filter((i) => !baseline.has(i)).length : 0,
    goneSinceConfirmed: confirmed ? [...baseline].filter((i) => !ids.includes(i)).length : 0,
    answered: g.answers?.complete ?? false,
    current: true,
    addable: g.shared ? [] : estate.loose,
  }
}

export function demoList(connectionId: string, estate: DemoGroups, rejected: boolean, now = Date.now()): ConnectionGroups {
  const groups = estate.groups
    .filter((g) => rejected || g.status !== 'rejected')
    .map((g) => {
      const { source: _s, confirmedAt: _c, confirmedWithoutEdit: _w, include: _i, exclude: _e, members: _m, truncated: _t, edges: _d, linked: _l, answers: _a, couldntSee: _n, addable: _x, addableTruncated: _y, ...summary } = view(g, estate)
      return summary
    })
  return {
    connectionId,
    snapshotId: `${connectionId.slice(0, 8)}-0000-4000-8000-000000000001`,
    build: { state: 'ready', builtAt: new Date(now - 3 * 3_600_000 + 60_000).toISOString() },
    groups,
    groupsTruncated: false,
    notInApplication: estate.loose.length ? [{ accountId: ACCOUNT, region: REGION, count: estate.loose.length }] : [],
  }
}

export function demoDetail(estate: DemoGroups, groupId: string): GroupDetail {
  const g = estate.groups.find((x) => x.id === groupId)
  if (!g) throw new ApiError(404, 'Group not found')
  return view(g, estate)
}

function writable(estate: DemoGroups, groupId: string, version: number): Stored {
  const g = estate.groups.find((x) => x.id === groupId)
  if (!g) throw new ApiError(404, 'Group not found')
  if (g.version !== version) throw new ApiError(409, CHANGED)
  if (g.shared) throw new ApiError(409, 'Shared groups are kept by Cloudoptics, so they cannot be changed.')
  return g
}

const memberIds = (g: Stored) => g.members.filter((m) => m.role === 'member').map((m) => m.nodeId)

export function demoEdit(estate: DemoGroups, groupId: string, body: GroupEdit): GroupDetail {
  const g = writable(estate, groupId, body.version)
  if (g.status === 'rejected') throw new ApiError(409, 'This group was rejected. Restore it first.')
  if (body.acknowledge && g.status !== 'confirmed') {
    throw new ApiError(409, 'Only a confirmed application has changes to mark as seen.')
  }
  let changed = false
  if (body.name !== undefined && body.name.trim() && body.name.trim() !== g.name) {
    g.name = body.name.trim()
    changed = true
  }
  for (const nodeId of body.include ?? []) {
    const found = estate.loose.find((n) => n.nodeId === nodeId)
    if (!found) throw new ApiError(409, 'Some of these resources are not in the latest map. Reload and choose again.')
    estate.loose = estate.loose.filter((n) => n.nodeId !== nodeId)
    g.members.push({
      ...member(found.shortId, found.kind, found.name ?? found.shortId, 'included by you'),
      nodeId,
      region: found.region,
    })
    g.include = [...new Set([...g.include, nodeId])].sort()
    g.exclude = g.exclude.filter((x) => x !== nodeId)
    if (g.status === 'confirmed') g.baseline.push(nodeId)
    changed = true
  }
  for (const nodeId of body.exclude ?? []) {
    const found = g.members.find((m) => m.nodeId === nodeId && m.role === 'member')
    if (!found) continue
    g.members = g.members.filter((m) => m.nodeId !== nodeId)
    estate.loose.push({ nodeId, kind: found.kind, name: found.name, shortId: found.shortId, region: found.region })
    g.exclude = [...new Set([...g.exclude, nodeId])].sort()
    g.include = g.include.filter((x) => x !== nodeId)
    g.baseline = g.baseline.filter((x) => x !== nodeId)
    changed = true
  }
  if (changed) g.edited = true
  if (body.acknowledge) g.baseline = memberIds(g)
  g.version += 1
  return view(g, estate)
}

export function demoDecide(estate: DemoGroups, groupId: string, action: GroupAction, version: number, now = Date.now()): GroupDetail {
  const g = writable(estate, groupId, version)
  if (action === 'restore') {
    if (g.status === 'suggested') throw new ApiError(409, 'This group is already a suggestion.')
    g.status = 'suggested'
    g.mergedInto = null
    g.confirmedAt = null
    g.confirmedWithoutEdit = null
  } else {
    if (g.status !== 'suggested') throw new ApiError(409, 'Only a suggested group can be confirmed or rejected.')
    if (action === 'confirm') {
      g.status = 'confirmed'
      g.confirmedAt = new Date(now).toISOString()
      g.confirmedWithoutEdit = g.signal === 'manual' ? null : !g.edited
      g.baseline = memberIds(g)
    } else {
      g.status = 'rejected'
      g.baseline = memberIds(g)
    }
  }
  g.version += 1
  return view(g, estate)
}

export function demoMerge(
  estate: DemoGroups,
  groupId: string,
  version: number,
  others: { id: string; version: number }[],
): GroupDetail {
  const target = writable(estate, groupId, version)
  const merged = others.map((o) => writable(estate, o.id, o.version))
  if (merged.some((o) => o.id === target.id)) throw new ApiError(409, 'Choose other groups to merge with this one.')
  if ([target, ...merged].some((g) => g.status === 'rejected')) {
    throw new ApiError(409, 'Only suggested and confirmed groups can be merged.')
  }
  for (const o of merged) {
    target.members.push(...o.members.filter((m) => m.role === 'member' && !target.members.some((t) => t.nodeId === m.nodeId)))
    o.status = 'rejected'
    o.mergedInto = target.id
    o.confirmedAt = null
    o.confirmedWithoutEdit = null
    o.version += 1
  }
  target.edited = true
  target.version += 1
  return view(target, estate)
}

export function demoCreate(estate: DemoGroups, body: GroupCreate, id: string, now = Date.now()): GroupDetail {
  const picked = body.nodeIds.map((nodeId) => estate.loose.find((n) => n.nodeId === nodeId))
  if (picked.some((n) => n === undefined)) {
    throw new ApiError(409, 'Some of these resources are not in the latest map. Reload and choose again.')
  }
  estate.loose = estate.loose.filter((n) => !body.nodeIds.includes(n.nodeId))
  const g = blank(id, body.connectionId, {
    name: body.name.trim(),
    signal: 'manual',
    status: 'confirmed',
    edited: true,
    confirmedAt: new Date(now).toISOString(),
    include: [...body.nodeIds].sort(),
    members: picked.map((n) => ({
      ...member(n!.shortId, n!.kind, n!.name ?? n!.shortId, 'included by you'),
      nodeId: n!.nodeId,
    })),
  })
  g.baseline = memberIds(g)
  estate.groups.push(g)
  return view(g, estate)
}

const ZONES = new Set(typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [])

export function demoAnswers(estate: DemoGroups, groupId: string, body: AnswersInput, now = Date.now()): GroupAnswers {
  const g = estate.groups.find((x) => x.id === groupId)
  if (!g) throw new ApiError(404, 'Group not found')
  if (g.status !== 'confirmed' || g.shared) {
    throw new ApiError(409, 'Only a confirmed application has the four questions. Confirm it first.')
  }
  if ((g.answers?.answeredAt ?? null) !== body.answeredAt) {
    throw new ApiError(409, 'These answers changed. Reload to see the latest.')
  }
  const tz = body.busiest === 'business_hours' ? (body.busiestTz ?? null) : null
  if (body.busiest === 'business_hours' && (!tz || (ZONES.size > 0 && !ZONES.has(tz)) )) {
    throw new ApiError(422, 'Request validation failed', [{ field: 'busiestTz', message: 'Choose a time zone' }])
  }
  const answers: GroupAnswers = {
    live: body.live ?? null,
    downtime: body.downtime ?? null,
    sensitivity: body.sensitivity ?? null,
    busiest: body.busiest ?? null,
    busiestTz: tz,
    complete: [body.live, body.downtime, body.sensitivity, body.busiest].every((v) => v != null),
    answeredAt: new Date(now).toISOString(),
    // A missing key keeps what is stored (plan Task 22), so the demo behaves as the API will.
    replaceable: body.replaceable !== undefined ? body.replaceable : ((g.answers as GroupAnswersDeploy | null)?.replaceable ?? null),
    firstRequestDelay:
      body.firstRequestDelay !== undefined ? body.firstRequestDelay : ((g.answers as GroupAnswersDeploy | null)?.firstRequestDelay ?? null),
  } as GroupAnswers
  g.answers = answers
  return answers
}

export const DEMO_MAP_SETTINGS = {
  appTagKeys: ['app', 'application', 'service', 'project', 'product'],
  envTagKeys: ['env', 'environment', 'stage'],
}
