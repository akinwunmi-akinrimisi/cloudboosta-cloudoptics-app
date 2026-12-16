// Plain words for the application screens (ADR-023 section 9). The server's own wording is
// shown as it comes for a refusal (409), since it says exactly what changed.

import type { GroupDetail, GroupMember, SplitRule } from '../../api/costmap'
import { ApiError } from '../../api/types'

export const plural = (n: number, one: string, many: string) => `${n.toLocaleString()} ${n === 1 ? one : many}`

export function groupProblem(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 403) return 'You are not allowed to do this. Ask a workspace admin or member.'
    if (error.status === 404) return 'Cloudoptics could not find this group any more. Go back to Applications.'
    return error.message
  }
  return 'Something went wrong. Try again.'
}

const KIND: Record<string, string> = {
  alb: 'Load balancer',
  nlb: 'Load balancer',
  target_group: 'Target group',
  ec2_instance: 'Server (EC2)',
  ebs_volume: 'Disk (EBS)',
  elastic_ip: 'Elastic IP',
  asg: 'Scaling group',
  rds_instance: 'Database',
  rds_cluster: 'Database cluster',
  elasticache: 'Cache',
  dynamodb_table: 'DynamoDB table',
  lambda: 'Lambda function',
  ecs_service: 'ECS service',
  eks_cluster: 'EKS cluster',
  eks_nodegroup: 'EKS node group',
  sqs_queue: 'Queue (SQS)',
  sns_topic: 'Topic (SNS)',
  s3_bucket: 'Bucket (S3)',
  apigw_rest: 'API',
  apigw_http: 'API',
  cloudfront: 'CloudFront distribution',
  nat_gateway: 'NAT gateway',
  igw: 'Internet gateway',
  eigw: 'Egress-only internet gateway',
  vpce_gateway: 'Gateway endpoint',
  vpce_interface: 'Interface endpoint',
  tgw_attachment: 'Transit gateway attachment',
  vpc_peering: 'Peering connection',
  route53_zone: 'DNS zone',
}

export const kindLabel = (kind: string) => KIND[kind] ?? kind.replaceAll('_', ' ')

export const nodeName = (m: { name: string | null; shortId: string }) => m.name ?? m.shortId

/** Region / AZ / subnet type, or "couldn't check" when the route tables were not readable. */
export function where(m: GroupMember): string {
  const parts = [m.region ?? 'Global']
  if (m.az) parts.push(m.az)
  if (m.subnetType === 'unknown') parts.push("subnet type couldn't check")
  else if (m.subnetType) parts.push(`${m.subnetType} subnet`)
  return parts.join(' / ')
}

/** Where a suggestion came from, in one sentence. */
export function sourceLine(g: GroupDetail): string {
  const from = g.source
  switch (g.signal) {
    case 'stack':
      return `Suggested from your CloudFormation stack ${from ?? ''}`.trim()
    case 'tag':
      return from ? `Suggested from the tag ${from}` : 'Suggested from your tags'
    case 'awsApplication':
      return from ? `Suggested from your myApplications application ${from}` : 'Suggested from myApplications'
    case 'component':
      return from ? `Suggested from resources connected to ${from}` : 'Suggested from how your resources connect'
    case 'manual':
      return 'Made by you'
    case 'shared':
      return 'Used by more than one application. Cloudoptics keeps this group.'
  }
}

export const STATUS_LABEL: Record<GroupDetail['status'], string> = {
  suggested: 'To review',
  confirmed: 'Confirmed',
  rejected: 'Rejected',
}

// --- Costs (stage 3) --------------------------------------------------------------------------

/** The allocation rules' version the server uses (apps/api costmap/allocation.py). */
export const RULES_VERSION = 'a1'

/** The short name on the "How it's counted" button. */
export const RULE_LABEL: Record<SplitRule, string> = {
  own: 'Only this application',
  alb_requests: 'By requests',
  nat_enis: 'Estimate',
  even: 'Evenly',
  even_fallback: 'Evenly',
  aws_split: 'From AWS',
  custom: 'Set by your team',
  excluded_low_confidence: 'Possible use',
  unallocated: 'Not used by an application',
}

const isoDay = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })
const isoDayYear = (iso: string) =>
  new Date(`${iso}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
const sentence = (note: string) => `${note.charAt(0).toUpperCase()}${note.slice(1)}${note.endsWith('.') ? '' : '.'}`

export const SHARED_VPC_NAT =
  "If other AWS accounts send traffic through it (a shared VPC), the part we can't match to an application uses this estimate."

/** What the rule means, in one or two sentences, from the rule and the server's note. */
export function ruleText(rule: SplitRule | null, note: string | null): string {
  const n = note ?? ''
  switch (rule) {
    case 'own':
      return 'Only this application.'
    case 'alb_requests': {
      const dates = /(\d{4}-\d{2}-\d{2})\u2013(\d{4}-\d{2}-\d{2})/.exec(n)
      return dates
        ? `Split by requests to each target group, ${isoDay(dates[1]!)} to ${isoDayYear(dates[2]!)}.`
        : 'Split by requests to each target group.'
    }
    case 'nat_enis': {
      const count = /(\d+) of (\d+)/.exec(n)
      const here = count ? ` (${count[1]} of ${count[2]} here)` : ''
      return `Estimate: split by running network interfaces in subnets that use this NAT gateway${here}. ${SHARED_VPC_NAT}`
    }
    case 'aws_split':
      return n ? `From AWS split cost data. ${sentence(n)}` : 'From AWS split cost data.'
    case 'even': {
      const count = /between (\d+) applications/.exec(n)
      return count ? `Split evenly between ${count[1]} applications.` : 'Split evenly.'
    }
    case 'even_fallback':
      return n ? `Split evenly: ${n}${n.endsWith('.') ? '' : '.'}` : 'Split evenly.'
    case 'custom':
      return 'Set by your team.'
    case 'excluded_low_confidence':
      return 'Possible use, not counted.'
    case 'unallocated':
      return n ? `Kept in the Shared group: ${n}.` : 'Kept in the Shared group.'
    default:
      return n ? sentence(n) : 'Not counted yet.'
  }
}

export const OUT_OF_DATE =
  "Your split no longer matches the applications using this resource. We're using the default rule until you save a new one."

/** Usage groups (ADR-023 section 5) as the child line reads them. */
export const USAGE_GROUP: Record<string, string> = {
  compute: 'running time',
  storage: 'storage',
  data_processing: 'data processing',
  data_transfer: 'data transfer',
  requests: 'requests',
  other: 'other',
}
