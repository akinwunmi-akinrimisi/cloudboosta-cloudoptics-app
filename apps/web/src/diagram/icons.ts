// Which icon each resource and box is drawn with (ADR-023 §7, standard S32).
//
// `aws` mode: the official AWS Architecture Icons, bundled unmodified under
// public/aws-icons/<ICON_SET>/ (scripts/aws-icons.mjs, MANIFEST.json). Resources are drawn at
// 48 px and group icons at 32 px, proportions kept. No AWS logo is ever bundled or drawn.
// `neutral` mode (CLOUDOPTICS_COSTMAP_AWS_ICONS=false, Q6): lucide glyphs (ISC) and plain
// boxes, and no file under aws-icons/ is referenced anywhere.
import {
  Archive,
  ArrowLeftRight,
  Bell,
  Box,
  Boxes,
  Cable,
  Cloud,
  Container,
  Copy,
  Cpu,
  Database,
  Globe,
  HardDrive,
  Landmark,
  Layers,
  LayoutGrid,
  Link,
  MapPin,
  MessageSquare,
  Network,
  Plug,
  Router,
  Server,
  Signpost,
  Split,
  SquareDashed,
  Table,
  Waypoints,
  Zap,
  type LucideIcon,
} from 'lucide-react'

import type { BoxKind, DiagramBox } from '../api/costmap'

export const ICON_SET = '2026-07-31'
export type IconMode = 'aws' | 'neutral'
export type Theme = 'light' | 'dark'

const GENERIC = 'Res_Generic-Application_48_Light.svg'

/** Resource kind -> package file (resources at 48 px). Kinds without their own icon use the
 * generic one, and the label says what it is. */
export const KIND_ICON: Record<string, string> = {
  ec2_instance: 'Res_Amazon-EC2_Instance_48.svg',
  ebs_volume: 'Res_Amazon-Elastic-Block-Store_Volume_48.svg',
  alb: 'Res_Elastic-Load-Balancing_Application-Load-Balancer_48.svg',
  nlb: 'Res_Elastic-Load-Balancing_Network-Load-Balancer_48.svg',
  nat_gateway: 'Res_Amazon-VPC_NAT-Gateway_48.svg',
  igw: 'Res_Amazon-VPC_Internet-Gateway_48.svg',
  vpce_gateway: 'Res_Amazon-VPC_Endpoints_48.svg',
  vpce_interface: 'Res_Amazon-VPC_Endpoints_48.svg',
  tgw_attachment: 'Res_AWS-Transit-Gateway_Attachment_48.svg',
  vpc_peering: 'Res_Amazon-VPC_Peering-Connection_48.svg',
  rds_instance: 'Res_Amazon-Aurora_Amazon-RDS-Instance_48.svg',
  rds_cluster: 'Arch_Amazon-RDS_48.svg',
  elasticache: 'Res_Amazon-ElastiCache_Cache-Node_48.svg',
  lambda: 'Res_AWS-Lambda_Lambda-Function_48.svg',
  ecs_service: 'Res_Amazon-Elastic-Container-Service_Service_48.svg',
  eks_cluster: 'Arch_Amazon-Elastic-Kubernetes-Service_48.svg',
  eks_nodegroup: 'Res_Amazon-EC2_Instances_48.svg',
  apigw_rest: 'Arch_Amazon-API-Gateway_48.svg',
  apigw_http: 'Arch_Amazon-API-Gateway_48.svg',
  cloudfront: 'Arch_Amazon-CloudFront_48.svg',
  s3_bucket: 'Res_Amazon-Simple-Storage-Service_Bucket_48.svg',
  dynamodb_table: 'Res_Amazon-DynamoDB_Table_48.svg',
  sqs_queue: 'Res_Amazon-Simple-Queue-Service_Queue_48.svg',
  sns_topic: 'Res_Amazon-Simple-Notification-Service_Topic_48.svg',
  route53_zone: 'Res_Amazon-Route-53-Hosted-Zone_48.svg',
  elastic_ip: 'Res_Amazon-EC2_Elastic-IP-Address_48.svg',
  eigw: GENERIC,
  other: GENERIC,
}

/** The package has dark variants for the general icons only (Res_48_Dark). */
const DARK_VARIANT: Record<string, string> = {
  [GENERIC]: 'Res_Generic-Application_48_Dark.svg',
  'Res_Internet_48_Light.svg': 'Res_Internet_48_Dark.svg',
}

export type BoxIconKey = Exclude<BoxKind, 'az' | 'region_services' | 'global_services' | 'subnet'> | 'subnet_public' | 'subnet_private'

/** Group icons (32 px). The AZ and the two service bands have none (label only, ADR §7); an
 * isolated subnet uses the private icon; a subnet we couldn't check has none (A7). */
export const BOX_ICON: Record<BoxIconKey, { light: string; dark: string }> = {
  internet: { light: 'Res_Internet_48_Light.svg', dark: 'Res_Internet_48_Dark.svg' },
  aws_cloud: { light: 'AWS-Cloud_32.svg', dark: 'AWS-Cloud_32_Dark.svg' },
  account: { light: 'AWS-Account_32.svg', dark: 'AWS-Account_32.svg' },
  region: { light: 'Region_32.svg', dark: 'Region_32.svg' },
  vpc: { light: 'Virtual-private-cloud-VPC_32.svg', dark: 'Virtual-private-cloud-VPC_32.svg' },
  subnet_public: { light: 'Public-subnet_32.svg', dark: 'Public-subnet_32.svg' },
  subnet_private: { light: 'Private-subnet_32.svg', dark: 'Private-subnet_32.svg' },
  asg: { light: 'Auto-Scaling-group_32.svg', dark: 'Auto-Scaling-group_32.svg' },
}

/** The key of a box's group icon and colours, or null for a label-only box. */
export function boxKey(box: Pick<DiagramBox, 'kind' | 'subnetType'>): BoxIconKey | null {
  switch (box.kind) {
    case 'az':
    case 'region_services':
    case 'global_services':
      return null
    case 'subnet':
      if (box.subnetType === 'public') return 'subnet_public'
      if (box.subnetType === 'private' || box.subnetType === 'isolated') return 'subnet_private'
      return null
    default:
      return box.kind
  }
}

/** The package file for a box in a theme, or null (label only). */
export function boxIconFile(box: Pick<DiagramBox, 'kind' | 'subnetType'>, theme: Theme): string | null {
  const key = boxKey(box)
  return key ? BOX_ICON[key][theme] : null
}

/** The package file for a resource kind in a theme. */
export function kindIconFile(kind: string, theme: Theme): string {
  const file = KIND_ICON[kind] ?? GENERIC
  return theme === 'dark' ? (DARK_VARIANT[file] ?? file) : file
}

/** Served from public/, under the app's base path (/app/, /demo/ or /). */
export function iconUrl(file: string): string {
  return `${import.meta.env.BASE_URL}aws-icons/${ICON_SET}/${file}`
}

/** Neutral glyphs (lucide-react, ISC) for every resource kind. */
export const NEUTRAL_ICON: Record<string, LucideIcon> = {
  ec2_instance: Server,
  ebs_volume: HardDrive,
  alb: Split,
  nlb: Split,
  nat_gateway: ArrowLeftRight,
  igw: Router,
  vpce_gateway: Plug,
  vpce_interface: Plug,
  tgw_attachment: Waypoints,
  vpc_peering: Link,
  rds_instance: Database,
  rds_cluster: Database,
  elasticache: Cpu,
  lambda: Zap,
  ecs_service: Container,
  eks_cluster: Boxes,
  eks_nodegroup: Server,
  apigw_rest: Signpost,
  apigw_http: Signpost,
  cloudfront: Globe,
  s3_bucket: Archive,
  dynamodb_table: Table,
  sqs_queue: MessageSquare,
  sns_topic: Bell,
  route53_zone: MapPin,
  elastic_ip: Cable,
  eigw: Box,
  other: Box,
}

/** Neutral glyphs for every box kind (plain boxes otherwise). */
export const NEUTRAL_BOX_ICON: Record<BoxKind, LucideIcon> = {
  internet: Globe,
  aws_cloud: Cloud,
  account: Landmark,
  region: MapPin,
  region_services: Layers,
  global_services: Globe,
  vpc: Network,
  az: LayoutGrid,
  subnet: SquareDashed,
  asg: Copy,
}

/** On every diagram and export in `aws` mode (Global Constraints; Trademark Guidelines §3(b)). */
export const ATTRIBUTION =
  'AWS Architecture Icons © Amazon Web Services. Amazon Web Services and AWS are trademarks of ' +
  'Amazon.com, Inc. or its affiliates. Cloudoptics is not affiliated with or endorsed by AWS.'
