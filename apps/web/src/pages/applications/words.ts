// Plain words for the application screens (ADR-023 section 9). The server's own wording is
// shown as it comes for a refusal (409), since it says exactly what changed.

import type { GroupDetail, GroupMember } from '../../api/costmap'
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
