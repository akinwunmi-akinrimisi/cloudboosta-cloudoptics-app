// Styles for the draw.io export, copied verbatim from the diagrams.net AWS 4 library:
// Sidebar-AWS4.js at jgraph/drawio 2b09b3e (dev, 14 Dec 2026), Apache-2.0. Each string is the
// first argument of createVertexTemplateEntry at the line named, with the palette variables
// substituted; __fixtures__/drawio-aws4-styles.json pins them and a test compares (plan Task 8).
// The only change: container=1 on the Availability Zone and the generic group, which the library
// leaves out, so they hold their resources the way the other groups do.

export type DrawioGroup = 'aws_cloud' | 'account' | 'region' | 'vpc' | 'az' | 'subnet_public' | 'subnet_private' | 'asg' | 'generic'

/** Which pinned library entry each style comes from. */
export const DRAWIO_LIBRARY_KEY = {
  group: {
    aws_cloud: 'aws_cloud',
    account: 'account',
    region: 'region',
    vpc: 'vpc',
    az: 'az',
    subnet_public: 'subnet_public',
    subnet_private: 'subnet_private',
    asg: 'asg',
    generic: 'generic_group',
  } as Record<DrawioGroup, string>,
  resource: {
    ec2_instance: 'ec2_instance',
    ebs_volume: 'ebs_volume',
    alb: 'alb',
    nlb: 'nlb',
    nat_gateway: 'nat_gateway',
    igw: 'igw',
    vpce_gateway: 'vpce',
    vpce_interface: 'vpce',
    tgw_attachment: 'tgw_attachment',
    vpc_peering: 'vpc_peering',
    rds_instance: 'rds_instance',
    rds_cluster: 'rds_cluster',
    elasticache: 'elasticache',
    lambda: 'lambda',
    ecs_service: 'ecs_service',
    eks_cluster: 'eks_cluster',
    eks_nodegroup: 'eks_nodegroup',
    apigw_rest: 'apigw',
    apigw_http: 'apigw',
    cloudfront: 'cloudfront',
    s3_bucket: 's3_bucket',
    dynamodb_table: 'dynamodb_table',
    sqs_queue: 'sqs_queue',
    sns_topic: 'sns_topic',
    route53_zone: 'route53_zone',
    elastic_ip: 'elastic_ip',
    eigw: 'generic',
    other: 'generic',
  } as Record<string, string>,
}

export const DRAWIO_GROUP: Record<DrawioGroup, string> = {
  // line 265: AWS Cloud
  aws_cloud: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_aws_cloud_alt;strokeColor=#232F3E;fillColor=none;verticalAlign=top;align=left;spacingLeft=30;fontColor=#232F3E;dashed=0;',
  // line 295: AWS Account
  account: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_account;strokeColor=#CD2264;fillColor=none;verticalAlign=top;align=left;spacingLeft=30;fontColor=#CD2264;dashed=0;',
  // line 269: Region
  region: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;strokeColor=#00A4A6;fillColor=none;verticalAlign=top;align=left;spacingLeft=30;fontColor=#147EBA;dashed=1;',
  // line 277: VPC
  vpc: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_vpc2;strokeColor=#8C4FFF;fillColor=none;verticalAlign=top;align=left;spacingLeft=30;fontColor=#AAB7B8;dashed=0;',
  // line 271: Availability Zone
  az: 'fillColor=none;strokeColor=#147EBA;dashed=1;verticalAlign=top;fontStyle=0;fontColor=#147EBA;whiteSpace=wrap;html=1;container=1;',
  // line 281: Public subnet
  subnet_public: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_security_group;grStroke=0;strokeColor=#7AA116;fillColor=#F2F6E8;verticalAlign=top;align=left;spacingLeft=30;fontColor=#248814;dashed=0;',
  // line 279: Private subnet
  subnet_private: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_security_group;grStroke=0;strokeColor=#00A4A6;fillColor=#E6F6F7;verticalAlign=top;align=left;spacingLeft=30;fontColor=#147EBA;dashed=0;',
  // line 275: Auto Scaling group
  asg: 'points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=12;fontStyle=0;container=1;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.groupCenter;grIcon=mxgraph.aws4.group_auto_scaling_group;grStroke=1;strokeColor=#D86613;fillColor=none;verticalAlign=top;align=center;fontColor=#D86613;dashed=1;spacingTop=25;',
  // line 301: Generic group
  generic: 'fillColor=none;strokeColor=#5A6C86;dashed=1;verticalAlign=top;fontStyle=0;fontColor=#5A6C86;whiteSpace=wrap;html=1;container=1;',
}

export const DRAWIO_RESOURCE: Record<string, string> = {
  // line 740: Instance
  ec2_instance: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#ED7100;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.instance2;',
  // line 2227: Volume
  ebs_volume: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#7AA116;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.volume;',
  // line 1944: Application Load Balancer
  alb: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.application_load_balancer;',
  // line 1968: Network Load Balancer
  nlb: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.network_load_balancer;',
  // line 1920: NAT Gateway
  nat_gateway: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.nat_gateway;',
  // line 1916: Internet Gateway
  igw: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.internet_gateway;',
  // line 1908: Endpoints
  vpce_gateway: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.endpoints;',
  // line 1908: Endpoints
  vpce_interface: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.endpoints;',
  // line 1914: Transit Gateway Attachment
  tgw_attachment: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.transit_gateway_attachment;',
  // line 1928: Peering Connection
  vpc_peering: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.peering;',
  // line 1014: RDS Instance
  rds_instance: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#C925D1;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.rds_instance;',
  // line 991: RDS
  rds_cluster: 'sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];outlineConnect=0;fontColor=#232F3E;fillColor=#C925D1;strokeColor=#ffffff;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.rds;',
  // line 1062: Cache Node
  elasticache: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#C925D1;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.cache_node;',
  // line 750: Lambda Function
  lambda: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#ED7100;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.lambda_function;',
  // line 914: Service
  ecs_service: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#ED7100;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.ecs_service;',
  // line 887: Elastic Kubernetes Service
  eks_cluster: 'sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];outlineConnect=0;fontColor=#232F3E;fillColor=#ED7100;strokeColor=#ffffff;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.eks;',
  // line 742: Instances
  eks_nodegroup: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#ED7100;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.instances;',
  // line 1835: API Gateway
  apigw_rest: 'sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];outlineConnect=0;fontColor=#232F3E;fillColor=#8C4FFF;strokeColor=#ffffff;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.api_gateway;',
  // line 1835: API Gateway
  apigw_http: 'sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];outlineConnect=0;fontColor=#232F3E;fillColor=#8C4FFF;strokeColor=#ffffff;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.api_gateway;',
  // line 1841: CloudFront
  cloudfront: 'sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];outlineConnect=0;fontColor=#232F3E;fillColor=#8C4FFF;strokeColor=#ffffff;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.cloudfront;',
  // line 2301: Bucket
  s3_bucket: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#7AA116;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.bucket;',
  // line 1060: Table
  dynamodb_table: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#C925D1;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.table;',
  // line 487: Queue
  sqs_queue: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#E7157B;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.queue;',
  // line 483: Topic
  sns_topic: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#E7157B;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.topic;',
  // line 1888: Hosted Zone
  route53_zone: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#8C4FFF;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.hosted_zone;',
  // line 698: Elastic IP Address
  elastic_ip: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#ED7100;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.elastic_ip_address;',
  // line 171: Generic Application
  eigw: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#232F3D;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.generic_application;',
  // line 171: Generic Application
  other: 'sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;fillColor=#232F3D;strokeColor=none;dashed=0;verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=12;fontStyle=0;aspect=fixed;pointerEvents=1;shape=mxgraph.aws4.generic_application;',
}

/** The library's template size per resource, for the icon's aspect ratio. */
export const DRAWIO_RESOURCE_SIZE: Record<string, { width: number; height: number }> = {
  ec2_instance: { width: 48, height: 48 },
  ebs_volume: { width: 62, height: 78 },
  alb: { width: 78, height: 78 },
  nlb: { width: 78, height: 78 },
  nat_gateway: { width: 78, height: 78 },
  igw: { width: 78, height: 78 },
  vpce_gateway: { width: 78, height: 78 },
  vpce_interface: { width: 78, height: 78 },
  tgw_attachment: { width: 78, height: 78 },
  vpc_peering: { width: 78, height: 78 },
  rds_instance: { width: 78, height: 78 },
  rds_cluster: { width: 78, height: 78 },
  elasticache: { width: 78, height: 78 },
  lambda: { width: 48, height: 48 },
  ecs_service: { width: 39, height: 48 },
  eks_cluster: { width: 78, height: 78 },
  eks_nodegroup: { width: 48, height: 48 },
  apigw_rest: { width: 78, height: 78 },
  apigw_http: { width: 78, height: 78 },
  cloudfront: { width: 78, height: 78 },
  s3_bucket: { width: 75, height: 78 },
  dynamodb_table: { width: 78, height: 78 },
  sqs_queue: { width: 78, height: 47 },
  sns_topic: { width: 78, height: 67 },
  route53_zone: { width: 78, height: 77 },
  elastic_ip: { width: 48, height: 20 },
  eigw: { width: 78, height: 78 },
  other: { width: 78, height: 78 },
}

/** Built-in draw.io shapes only, for neutral mode (Q6) and for the text cells in both modes. */
export const DRAWIO_NEUTRAL = {
  box: 'rounded=0;whiteSpace=wrap;html=1;fillColor=none;strokeColor=#4b5876;dashed=1;verticalAlign=top;align=left;spacingLeft=8;fontColor=#0b1f4b;fontStyle=1;container=1;collapsible=0;recursiveResize=0;',
  node: 'rounded=1;whiteSpace=wrap;html=1;fillColor=#ffffff;strokeColor=#4b5876;fontColor=#0b1f4b;fontSize=11;',
  /** A resource's cost, under it: a separate cell, so the customer can delete the costs. */
  badge: 'text;html=1;align=center;verticalAlign=middle;whiteSpace=wrap;fontStyle=1;fontSize=11;fontColor=#0b1f4b;',
  /** A box's total, right-aligned on its own row under the box's name. */
  total: 'text;html=1;align=right;verticalAlign=middle;whiteSpace=wrap;fontSize=11;fontColor=#0b1f4b;',
  /** The first header line: the application's name. */
  title: 'text;html=1;align=left;verticalAlign=top;whiteSpace=wrap;fontSize=16;fontStyle=1;fontColor=#0b1f4b;',
  /** Header, key and attribution lines. */
  text: 'text;html=1;align=left;verticalAlign=top;whiteSpace=wrap;fontSize=12;fontColor=#0b1f4b;',
} as const

/** A link: orthogonal, styled by how we know it (as on screen; the key says what each means). */
export function drawioEdgeStyle(provenance: string): string {
  const dash = provenance === 'inferred' ? 'dashed=1;dashPattern=8 4;' : provenance === 'bill' ? 'dashed=1;dashPattern=2 4;' : ''
  const start = provenance === 'customer' ? 'startArrow=oval;startFill=1;' : ''
  return `edgeStyle=orthogonalEdgeStyle;html=1;rounded=0;endArrow=classic;strokeColor=#4b5876;${dash}${start}`
}
