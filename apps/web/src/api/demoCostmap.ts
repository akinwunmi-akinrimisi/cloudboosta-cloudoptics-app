// Canned application-map answers for the demo (DemoApi). Nothing here talks to the server.

import type { Connection } from './types'
import type { MapCoverage, MapUpdate } from './costmap'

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
