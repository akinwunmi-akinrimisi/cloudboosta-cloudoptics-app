// The application map's API (ADR-023): field names are the server's (apps/api costmap/routes.py).

/** Where the map is in its life on one AWS connection. */
export type MapAccess = 'off' | 'requested' | 'on' | 'lost'

export type DiscoveryStatus = 'succeeded' | 'partial' | 'failed'

/** One thing a discovery could not see, in the server's words (shown as they come). */
export interface CouldntSee {
  item: string
  detail: string
}

/** The newest good snapshot of a connection, else its newest finished one. */
export interface MapLatest {
  snapshotId: string
  status: DiscoveryStatus
  startedAt: string
  finishedAt: string | null
  regions: string[]
  nodeCount: number
  /** Resource kind (raw node kind, for example ec2_instance) to how many were found. */
  countsByKind: Record<string, number>
  /** The server puts a fixed "Last check" line first when the newest run failed. */
  couldntSee: CouldntSee[]
}

/** The newest run that is not still running, even when `latest` is an older good one. */
export interface MapLastRun {
  status: DiscoveryStatus
  startedAt: string
  finishedAt: string | null
}

/** One entry per AWS connection (GET /v1/tenants/{t}/map/coverage). */
export interface MapCoverage {
  connectionId: string
  mapAccess: MapAccess
  mapCheckedAt: string | null
  lastRun: MapLastRun | null
  latest: MapLatest | null
}

/** POST /v1/tenants/{t}/connections/{c}/map/enable (admin): where to set the stack parameter. */
export interface MapUpdate {
  updateUrl: string
  /** stack_update: update the access stack in place; move: create the access stack, map on. */
  link: 'stack_update' | 'move'
  parameter: 'EnableApplicationMap'
  value: 'true'
}

/** POST /v1/tenants/{t}/map/refresh (member and up): connections queued for discovery. */
export interface MapRefresh {
  queued: number
}

/** The fixed line the server puts first in `couldntSee` when the newest run failed. */
export const LAST_CHECK_ITEM = 'Last check'

/**
 * Only an https address on console.aws.amazon.com, or a Region subdomain of it, is opened from
 * the app: the server builds the link, and this checks it still points at AWS.
 */
export function isAwsConsoleUrl(value: string): boolean {
  let url: URL
  try {
    url = new URL(value)
  } catch {
    return false
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.port) return false
  return /^([a-z0-9-]+\.)?console\.aws\.amazon\.com$/.test(url.hostname)
}

// --- Application groups (stage 2; apps/api costmap/group_routes.py) -------------------------

export type GroupStatus = 'suggested' | 'confirmed' | 'rejected'
export type GroupSignal = 'awsApplication' | 'stack' | 'tag' | 'component' | 'manual' | 'shared'

/**
 * ready: grouped with the current rules. pending: grouping now. stale: grouped with older rules,
 * or the last try failed (retried every hour). none: no discovery has finished yet.
 */
export interface GroupBuild {
  state: 'ready' | 'pending' | 'stale' | 'none'
  builtAt: string | null
}

export interface GroupSummary {
  id: string
  connectionId: string
  name: string
  suggestedName: string | null
  signal: GroupSignal
  status: GroupStatus
  shared: boolean
  edited: boolean
  memberCount: number
  newSinceConfirmed: number
  goneSinceConfirmed: number
  /** All four questions answered. */
  answered: boolean
  /** Sent back with every change: a stale one gets 409. */
  version: number
  /** Seen in the newest map. */
  current: boolean
  mergedInto: string | null
}

export interface Leftover {
  accountId: string
  region: string | null
  count: number
}

/** GET /v1/tenants/{t}/map/applications: one entry per AWS connection with the map on or lost. */
export interface ConnectionGroups {
  connectionId: string
  snapshotId: string | null
  build: GroupBuild
  groups: GroupSummary[]
  groupsTruncated: boolean
  notInApplication: Leftover[]
}

export type SubnetType = 'public' | 'private' | 'isolated' | 'unknown'
export type Confidence = 'high' | 'medium' | 'low'

export interface GroupMember {
  nodeId: string
  kind: string
  name: string | null
  shortId: string
  region: string | null
  az: string | null
  /** unknown: in a subnet whose route tables we could not read. null: not in a subnet. */
  subnetType: SubnetType | null
  role: 'member' | 'shared_use'
  reason: string
  /** A shared use found by inference; low means "possible" (a security group admitting itself). */
  confidence: Confidence | null
  newSinceConfirmed: boolean
  alsoMatches: { id: string; name: string }[]
}

export interface GroupEdge {
  src: string
  dst: string
  kind: string
  provenance: 'config' | 'derived' | 'inferred' | 'customer' | 'bill'
  confidence: Confidence | null
  evidence: string
}

export type Live = 'live' | 'pre_launch' | 'internal' | 'not_used'
export type Downtime = 'minutes' | 'hours' | 'day' | 'longer'
export type Sensitivity = 'public' | 'internal' | 'personal' | 'payment_or_health'
export type Busiest = 'business_hours' | 'evenings' | 'around_the_clock' | 'unknown'

/** The four questions (ADR-023 section 4). null: not answered yet. */
export interface GroupAnswers {
  live: Live | null
  downtime: Downtime | null
  sensitivity: Sensitivity | null
  busiest: Busiest | null
  busiestTz: string | null
  complete: boolean
  answeredAt: string | null
}

/** PUT …/answers: a missing or null field means "not answered yet". */
export interface AnswersInput {
  live?: Live | null
  downtime?: Downtime | null
  sensitivity?: Sensitivity | null
  busiest?: Busiest | null
  busiestTz?: string | null
  /** The `answeredAt` the form was loaded with (null before the first answers): 409 if it moved. */
  answeredAt: string | null
}

/** GET /v1/tenants/{t}/map/applications/{g}. */
export interface GroupDetail extends GroupSummary {
  /** What it was suggested from: a stack name, a tag (app=shop, env=prod), an application or a resource. */
  source: string | null
  confirmedAt: string | null
  confirmedWithoutEdit: boolean | null
  include: string[]
  exclude: string[]
  members: GroupMember[]
  truncated: boolean
  edges: GroupEdge[]
  /** The same application tag in another environment. */
  linked: { id: string; name: string; env: string | null }[]
  answers: GroupAnswers | null
  couldntSee: CouldntSee[]
  /** Resources not in any application, to add by hand. */
  addable: { nodeId: string; kind: string; name: string | null; shortId: string; region: string | null }[]
  addableTruncated: boolean
}

/** PATCH …/applications/{g}: include adds resources, exclude takes them out. */
export interface GroupEdit {
  version: number
  name?: string
  include?: string[]
  exclude?: string[]
  acknowledge?: boolean
}

export interface GroupCreate {
  connectionId: string
  name: string
  nodeIds: string[]
}

export interface MapSettings {
  appTagKeys: string[]
  envTagKeys: string[]
}

/** The saved settings; `regrouping` connections are being regrouped with them (a job each). */
export interface MapSettingsSaved extends MapSettings {
  regrouping: number
}

export type GroupAction = 'confirm' | 'reject' | 'restore'
