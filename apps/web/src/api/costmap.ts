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
