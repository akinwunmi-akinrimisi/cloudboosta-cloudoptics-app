// The application map's API (ADR-023): field names are the server's (apps/api costmap/routes.py).

import { formatDual, formatMoney, type CurrencyMode, type FxRate } from '../lib/currency'

/** Where the map is in its life on one AWS connection. */
export type MapAccess = 'off' | 'requested' | 'on' | 'lost'

export type DiscoveryStatus = 'succeeded' | 'partial' | 'failed'

/** One thing a discovery could not see, in the server's words (shown as they come). */
export interface CouldntSee {
  item: string
  detail: string
  /** Stable name of the line (stage 4; apps/api costmap/couldnt_see.py KEYS). */
  key?: string
  /** An amount the line is about, in USD; shown in the viewer's currency. */
  costUsd?: string | null
  /** Where the customer can let us see more (`cw_limit` and `compute_optimizer`: deployment advice). */
  link?: 'map_role' | 'split_data' | 'refresh' | 'cw_limit' | 'compute_optimizer' | null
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
/** Questions 5 and 6 (ADR-024): yes, no or don't know; left out by an API without deployment advice. */
export type YesNo = 'yes' | 'no' | 'dont_know'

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
  /** Optional; sent only for a workspace that has deployment advice. */
  replaceable?: YesNo | null
  firstRequestDelay?: YesNo | null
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

// --- Costs (stage 3; apps/api costmap/cost_routes.py) ---------------------------------------

/**
 * Money from the cost routes: USD as a decimal string (the server keeps Decimal end to end).
 * Turn it into a number only to format it.
 */
export type UsdText = string

/** The cost period: the last complete days the bill holds (through = newest bill day - 1). */
export interface CostPeriod {
  start: string
  through: string
  days: number
}

/** The period's rate for the workspace's currency: each day's rate weighted by that day's spend. */
export interface PeriodFx {
  currency: string
  rate: string
  estimated: boolean
  basis: string
}

export type SplitDataState = 'off' | 'waiting' | 'on' | 'unknown'

/**
 * ready: costed with the newest map. pending: a newer map is being costed (these figures are the
 * last ones). no_bills: costed, but no bill has arrived yet. none: no map yet.
 */
export type CostState = 'ready' | 'pending' | 'no_bills' | 'none'

/** GET /v1/tenants/{t}/map/costs: one entry per AWS connection with the map on or lost. */
export interface MapCosts {
  connectionId: string
  snapshotId: string | null
  state: CostState
  period: CostPeriod | null
  totalUsd: UsdText | null
  reconciled: boolean | null
  /** null with fxMissing: a day with spend had no rate, so amounts stay in USD. */
  fx: PeriodFx | null
  fxMissing: boolean
  applications: { groupId: string; costUsd: UsdText; sharedInUsd: UsdText }[]
  shared: { groupId: string; costUsd: UsdText }[]
  notInApplicationUsd: UsdText | null
  dataTransferNotTied: { accountId: string; region: string | null; costUsd: UsdText }[]
  /** Charge categories with no resource: Usage, Tax, Credit, purchases and so on. */
  notTied: { category: string | null; costUsd: UsdText }[]
  costedNotDiscovered: {
    totalUsd: UsdText
    count: number
    top: {
      accountId: string | null
      region: string | null
      service: string | null
      resourceId: string | null
      label: string
      costUsd: UsdText
      large: boolean
    }[]
    byService: { service: string | null; count: number; costUsd: UsdText }[]
  } | null
  split: { state: SplitDataState; containersSince: string | null; networkingSince: string | null }
  joinStats: {
    byRule: Record<string, number>
    byServiceUnmatched: Record<string, number>
    dataTransferWithId: number
    ambiguous: number
    clamped: number
  } | null
}

/** How a shared resource's cost is split (the server's rule names, versioned "a1"). */
export type SplitRule =
  | 'own'
  | 'alb_requests'
  | 'nat_enis'
  | 'even'
  | 'even_fallback'
  | 'aws_split'
  | 'custom'
  | 'excluded_low_confidence'
  | 'unallocated'

/** One resource on an application's cost panel. */
export interface CostLine {
  nodeId: string
  kind: string
  name: string
  shortId: string
  role: 'member' | 'shared_use'
  /** This application's part of the resource, 0 to 1 (5 places). */
  share: string | null
  rule: SplitRule | null
  /** The server's fixed-template note for the rule (dates, counts, reasons). */
  note: string | null
  nodeCostUsd: UsdText
  allocatedUsd: UsdText
  /** compute, storage, data_processing, data_transfer, requests, other. */
  byGroup: Record<string, UsdText>
  source: 'bill' | 'aws_split'
  /** EBS volumes attached to this instance (display only; each is also its own line). */
  children: { nodeId: string; kind: string; name: string; costUsd: UsdText }[]
  /** The applications this resource is split between, with today's shares; empty when it can't be split. */
  users: { groupId: string; share: string | null }[]
  /** Sent back with a split change (0 when there is no custom split). */
  overrideVersion: number
}

/** PUT …/map/splits/{connection}/{node}: a custom split (shares add up to 1), or back to the rule. */
export interface SplitInput {
  version: number
  mode: 'rule' | 'custom'
  /** Decimal strings with 5 places, one per application in `users`. */
  shares?: { groupId: string; share: string }[]
}

export interface SplitSaved {
  nodeId: string
  version: number
  mode: 'rule' | 'custom'
  shares: { groupId: string; share: string | null; rule: SplitRule | null; note: string | null; allocatedUsd: UsdText }[]
}

/** GET /v1/tenants/{t}/map/applications/{g}/costs. */
export interface ApplicationCosts {
  groupId: string
  connectionId: string
  snapshotId: string | null
  costUsd: UsdText
  period: CostPeriod | null
  lines: CostLine[]
  couldNotSplit: string[]
  overridesOutOfDate: string[]
  truncated: boolean
}

/** GET /v1/tenants/{t}/map/split-data: is AWS split cost data reaching us? */
export interface SplitData {
  connectionId: string
  /** False until Cloudoptics offers the opt-in (the page says "Coming soon"). */
  offer: boolean
  /** What the export definition said at the last check; left out when never checked. */
  export?: 'on' | 'off' | 'unknown' | null
  checkedAt?: string | null
  state: SplitDataState
  containersSince?: string | null
  networkingSince?: string | null
  /** The optional NAT gateway template (founder O1): the customer runs it; Cloudoptics never does. */
  natTemplateUrl: string
  /** Admins only. */
  stackUpdateUrl?: string | null
  stackVersion?: string | null
  needsTemplate?: boolean | null
}

/** The period rate as the formatter's rate; null for USD (nothing to convert). */
export function costFx(fx: PeriodFx | null): FxRate | null {
  if (!fx || fx.currency === 'USD') return null
  return { currency: fx.currency, rate: Number(fx.rate), estimated: fx.estimated }
}

/** A cost route amount in the viewer's currency mode, at the period rate. */
export function formatCostMoney(usd: UsdText | number, fx: FxRate | null, view: CurrencyMode): string {
  return formatDual(Number(usd), view, fx)
}

const roundHalfAway = (x: number) => Math.sign(x) * Math.round(Math.abs(x))

/**
 * Rounds parts to whole minor units so they add up to the total rounded once: each part is
 * floored and the units left over go to the largest remainders (as the demo's share
 * quantiser does). When the parts are too far from the total to share out (the figures are
 * not reconciled), each part is rounded on its own and the gap stays visible.
 */
export function shareOut(parts: number[], total: number): { parts: number[]; total: number } {
  const whole = roundHalfAway(total)
  const floors = parts.map(Math.floor)
  const left = whole - floors.reduce((n, x) => n + x, 0)
  if (left < 0 || left > parts.length) return { parts: parts.map(roundHalfAway), total: whole }
  const order = parts.map((p, i) => [p - floors[i]!, i] as const).sort((a, b) => b[0] - a[0] || a[1] - b[1])
  for (const [, i] of order.slice(0, left)) floors[i]! += 1
  return { parts: floors, total: whole }
}

/**
 * A table of USD amounts and their total in the viewer's currency mode, so the displayed
 * rows add up to the displayed total in USD, local and both views.
 */
export function formatCostParts(
  parts: (UsdText | number)[],
  total: UsdText | number,
  fx: FxRate | null,
  view: CurrencyMode,
): { parts: string[]; total: string } {
  const inMinor = (rate: number) =>
    shareOut(
      parts.map((p) => Number(p) * rate * 100),
      Number(total) * rate * 100,
    )
  const text = (minor: number, currency: string, approx: boolean) =>
    `${approx ? '≈' : ''}${formatMoney(minor / 100, currency)}`
  const usd = inMinor(1)
  const usdText = { parts: usd.parts.map((m) => text(m, 'USD', false)), total: text(usd.total, 'USD', false) }
  if (view === 'usd' || fx === null) return usdText
  const local = inMinor(fx.rate)
  const est = fx.estimated ?? false
  const localText = {
    parts: local.parts.map((m) => text(m, fx.currency, est)),
    total: text(local.total, fx.currency, est),
  }
  if (view === 'local') return localText
  return {
    parts: usdText.parts.map((u, i) => `${u} · ${localText.parts[i]}`),
    total: `${usdText.total} · ${localText.total}`,
  }
}

// --- Diagram (stage 4; apps/api costmap/diagram_routes.py) ----------------------------------

export type BoxKind =
  | 'internet'
  | 'aws_cloud'
  | 'account'
  | 'region'
  | 'region_services'
  | 'global_services'
  | 'vpc'
  | 'az'
  | 'subnet'
  | 'asg'

/** One box of the containment tree: AWS Cloud > (Account) > Region > VPC > AZ > subnet > ASG. */
export interface DiagramBox {
  boxId: string
  kind: BoxKind
  /** Region code, VPC name, AZ name, or "Public subnet · name"; never an ARN. */
  label: string
  parent: string | null
  subnetType: 'public' | 'private' | 'isolated' | null
}

export type Provenance = 'config' | 'derived' | 'inferred' | 'customer' | 'bill'

/** One drawn resource, placed in exactly one box, with its cost for this application. */
export interface DiagramNode {
  nodeId: string
  kind: string
  /** The name, else the short id; never an ARN. */
  label: string
  shortId: string
  boxId: string
  role: 'member' | 'shared_use'
  /** Used by more than one application: dashed outline and the word "shared". */
  shared: boolean
  /** A low-confidence use: the word "possible" and no money. */
  possible: boolean
  /** More than 1 when drawn at VPC level because it spans Availability Zones. */
  spansAzs: number
  /** The Auto Scaling group's name when its box is not drawn. */
  asg: string | null
  /** RDS Multi-AZ standby. */
  standbyAz: string | null
  nodeCostUsd: UsdText | null
  /** null before costing, or for a possible use. */
  allocatedUsd: UsdText | null
  share: string | null
  rule: SplitRule | null
  note: string | null
  source: 'bill' | 'aws_split' | null
}

/** A link between two resources, or from a box (Internet, a subnet) to a resource. */
export interface DiagramEdge {
  src: string
  dst: string
  kind: string
  provenance: Provenance
  confidence: Confidence | null
  /** What the link was collapsed through (target_group, route_table). */
  via: string[]
}

/** GET /v1/tenants/{t}/map/applications/{g}/diagram. */
export interface Diagram {
  groupId: string
  connectionId: string
  snapshotId: string | null
  name: string
  status: GroupStatus
  diagramVersion: string
  snapshotAt: string | null
  costState: CostState
  period: CostPeriod | null
  fx: PeriodFx | null
  fxMissing: boolean
  /** The application's total: drawn + not drawn + rounding (exact). */
  totalUsd: UsdText | null
  /** Members not drawn (target groups, Auto Scaling groups, past the cap): their own lines. */
  notDrawnUsd: UsdText | null
  /** What per-line rounding leaves (micro-dollars): total - drawn - not drawn. */
  roundingUsd: UsdText | null
  /** Data transfer not tied to a resource, across the account: context, never in the total. */
  notTiedUsd: UsdText | null
  notTiedBreakdown: { category: string | null; costUsd: UsdText }[]
  icons: 'aws' | 'neutral'
  iconSet: string
  boxes: DiagramBox[]
  nodes: DiagramNode[]
  edges: DiagramEdge[]
  truncated: boolean
  couldntSee: CouldntSee[]
}
