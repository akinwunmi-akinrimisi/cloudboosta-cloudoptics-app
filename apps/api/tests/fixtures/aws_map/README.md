# AWS map fixtures

Recorded response shapes for the cost map collectors (ADR-023 section 12). Every file is the JSON
form boto3 returns for the operation, with the fields and nesting of the documented response. The
tests load them through `botocore.stub.Stubber`, which validates each one against the service
model, so a field that is not in the model fails the test. Values are made up (account
111122223333, `*EXAMPLE` ids); a few are taken from the API Reference sample responses (route
table, NAT gateway, network interfaces, instance, volume, peering connection, egress-only gateway).

Service models: botocore 1.44.6 `data/<service>/<version>/service-2.json`. API Reference pages are
under https://docs.aws.amazon.com/AWSEC2/latest/APIReference/ (`API_<Operation>.html`) and the
other service references named below; all read 15 Dec 2026.

| Files | Service model | API Reference |
|---|---|---|
| `ec2_describe_*` (19 files; `ec2_describe_instances_page1/2` are two pages joined by `NextToken`; `ec2_describe_nat_gateways_regional.json`: see the last section) | ec2 2016-11-15 | EC2 API Reference: `DescribeAvailabilityZones`, `DescribeVpcs`, `DescribeSubnets`, `DescribeRouteTables`, `DescribeInternetGateways`, `DescribeEgressOnlyInternetGateways`, `DescribeNatGateways`, `DescribeVpcEndpoints`, `DescribeVpcPeeringConnections`, `DescribeTransitGatewayAttachments`, `DescribeSecurityGroups`, `DescribeSecurityGroupRules`, `DescribeNetworkInterfaces`, `DescribeInstances`, `DescribeVolumes`, `DescribeAddresses` |
| `elbv2_describe_*` | elbv2 2015-12-01 | Elastic Load Balancing API Reference v2: `DescribeLoadBalancers`, `DescribeListeners`, `DescribeRules`, `DescribeTargetGroups`, `DescribeTargetHealth`, `DescribeTags` |
| `ecs_*` | ecs 2014-11-13 | Amazon ECS API Reference: `ListClusters`, `DescribeClusters`, `ListServices`, `DescribeServices` |
| `eks_*` | eks 2017-11-01 | Amazon EKS API Reference: `ListClusters`, `DescribeCluster`, `ListNodegroups`, `DescribeNodegroup` |
| `lambda_list_event_source_mappings.json` | lambda 2015-03-31 | AWS Lambda API Reference: `ListEventSourceMappings` |
| `rds_describe_db_instances.json`, `rds_describe_db_clusters.json`, `rds_describe_db_subnet_groups.json` | rds 2014-10-31 | Amazon RDS API Reference: `DescribeDBInstances`, `DescribeDBClusters`, `DescribeDBSubnetGroups` (tags come in each item's `TagList`) |
| `elasticache_describe_cache_clusters.json`, `elasticache_describe_replication_groups.json`, `elasticache_describe_serverless_caches.json`, `elasticache_describe_cache_subnet_groups.json` | elasticache 2015-02-02 | Amazon ElastiCache API Reference: `DescribeCacheClusters`, `DescribeReplicationGroups`, `DescribeServerlessCaches`, `DescribeCacheSubnetGroups` |
| `dynamodb_list_tables.json`, `dynamodb_describe_table.json`, `dynamodb_describe_table_on_demand.json` | dynamodb 2012-08-10 | Amazon DynamoDB API Reference: `ListTables`, `DescribeTable` (the `Music` table follows the API Reference sample) |
| `sqs_list_queues.json`, `sqs_get_queue_attributes.json`, `sqs_get_queue_attributes_plain.json` | sqs 2012-11-05 | Amazon SQS API Reference: `ListQueues`, `GetQueueAttributes` (`RedrivePolicy` is the documented JSON string with `deadLetterTargetArn` and `maxReceiveCount`) |
| `sns_list_topics.json` | sns 2010-03-31 | Amazon SNS API Reference: `ListTopics` |
| `apigateway_get_rest_apis.json`, `apigateway_get_vpc_links.json` | apigateway 2015-07-09 | Amazon API Gateway REST API Reference: `GET /restapis`, `GET /vpclinks` |
| `apigatewayv2_get_apis.json` | apigatewayv2 2018-11-29 | Amazon API Gateway Version 2 API Reference: `GET /v2/apis` |

Fields the collectors must drop (key pair name, instance profile, IP addresses, listener
certificates, an HTTP header condition value, task definition, SSH key, node role, descriptions,
RDS master user name, database name, endpoint and secret ARN, cache endpoints, an API policy and
CORS settings, extra queue attributes)
are present on purpose, so the tests prove they do not reach `attrs`. Timestamp fields are left
out; they are optional in every model and the collectors never read them.

## Account-wide collectors (Task 6)

Same rules: JSON form of the documented response, values made up (account 111122223333). Service
models: botocore 1.44.6. Fields the collectors must drop (bucket owner, stack template description
and status reason, drift information, application description and integrations, record counts of
other kinds, Resource Explorer properties) are present on purpose. Stack and stack resource
summaries carry the timestamps their models require, as ISO strings.

| Files | Service model | API Reference |
|---|---|---|
| `s3_list_buckets.json`, `s3_get_bucket_tagging.json` | s3 2006-03-01 | Amazon S3 API Reference: `ListBuckets` (`BucketRegion` in each bucket, `MaxBuckets`, `ContinuationToken`), `GetBucketTagging` |
| `cloudformation_list_stacks.json`, `cloudformation_list_stack_resources*.json` | cloudformation 2010-05-15 | AWS CloudFormation API Reference: `ListStacks` (`ParentId` and `RootId` on a nested stack), `ListStackResources` |
| `tagging_get_resources.json` | resourcegroupstaggingapi 2017-01-26 | Resource Groups Tagging API Reference: `GetResources` (`ResourceTagMappingList`, `PaginationToken`) |
| `appregistry_list_applications.json`, `appregistry_get_application.json` | servicecatalog-appregistry 2020-06-24 | AWS Service Catalog AppRegistry API Reference: `ListApplications`, `GetApplication` (`applicationTag` holds the `awsApplication` tag) |
| `route53_list_hosted_zones.json` | route53 2013-04-01 | Amazon Route 53 API Reference: `ListHostedZones` |
| `resource_explorer_list_resources.json` | resource-explorer-2 2022-07-28 | AWS Resource Explorer API Reference: `ListResources` (resource type strings follow the "Supported resource types" page, read 15 Dec 2026) |

## Fixture accounts (cost map stage 2)

`accounts/three_tier/`, `accounts/serverless/` and `accounts/messy/` are the three synthetic
accounts of ADR-023 section 12, one folder per account (account 111122223333, us-east-1).
`tests/costmap_accounts.py` serves them to the real S1 collectors through boto3 clients with the
allow-list guard on, and checks every response with `Stubber.add_response` against the botocore
service model before serving it. Each file is the documented response of one operation, named
`<boto3 service>_<operation>.json`. A call made once per parent is answered from
`{"byParam": "<request parameter>", "responses": {"<value>": <documented response>}}`; the
inner objects are the documented shape. A missing file, or a value with no entry, answers `{}`.

- **three_tier**: 2 AZs; an internet-facing ALB, its listener and default rule, an instance
  target group with two instances carrying the AWS-applied `aws:autoscaling:groupName` tag; RDS
  PostgreSQL Multi-AZ reached through a security group reference on 5432; one NAT gateway per
  AZ; tags `app=shop`, `env=prod`; root stack `shop-prod` and nested stack
  `shop-prod-Network-ABC` (`ParentId`/`RootId` set) holding the network and a flow-log bucket.
- **serverless**: API Gateway REST API; Lambda functions known only from tagging, from event
  source mappings (one on the queue through an alias, one on the dead-letter queue, one on the
  DynamoDB stream) and none from Lambda calls; an SQS queue with a dead-letter queue
  (`RedrivePolicy`); a DynamoDB table with a stream; two S3 buckets; an SNS topic; a CloudFront
  distribution known from tagging; an AppRegistry application whose `applicationTag` value is a
  resource-group ARN. Half the resources carry `awsApplication` = the application ARN, one
  bucket carries the `applicationTag` value, the rest only `app`/`env`; a log group and an
  EventBridge rule are tag-only ARNs that are not nodes.
- **messy**: untagged (Name tags only); 3 AZs and one NAT gateway; gp2 volumes; single-AZ MySQL;
  an Aurora PostgreSQL cluster and instance; two ALBs (one with an `ip` target group served by
  an ECS service, and a `lambda` target group behind a path rule); an EKS cluster and node
  group; a `dev` instance with an Elastic IP; a subnet with no association (the main table,
  which still routes to the internet gateway); an isolated subnet whose only non-local route is
  an S3 gateway endpoint prefix list; a subnet whose internet route is `blackhole`; a second
  VPC with an interface holding the same private IP as the ECS task; egress-only, transit
  gateway and peering routes; security group rules by reference (default port, other port,
  all traffic, egress, CIDR only); stacks `cloudoptics-access`, `CDKToolkit` and a
  `StackSet-*` instance.

| Files (in each account folder that has them) | API Reference (read 16 Dec 2026) |
|---|---|
| `ec2_describe_route_tables.json` | https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeRouteTables.html, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Route.html, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_RouteTableAssociation.html; subnet types and main route table: https://docs.aws.amazon.com/vpc/latest/userguide/configure-subnets.html, https://docs.aws.amazon.com/vpc/latest/userguide/VPC_Route_Tables.html |
| `ec2_describe_security_group_rules.json`, `ec2_describe_security_groups.json` | https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSecurityGroupRules.html, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_SecurityGroupRule.html, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ReferencedSecurityGroup.html |
| `ec2_describe_network_interfaces.json` | https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NetworkInterface.html |
| `ec2_describe_instances.json` | https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Instance.html; the `aws:autoscaling:groupName` tag: https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-tagging.html |
| `ec2_describe_volumes.json` | https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_VolumeAttachment.html |
| `ec2_describe_addresses.json` | https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Address.html |
| `ec2_describe_availability_zones.json`, `ec2_describe_vpcs.json`, `ec2_describe_subnets.json`, `ec2_describe_internet_gateways.json`, `ec2_describe_egress_only_internet_gateways.json`, `ec2_describe_nat_gateways.json`, `ec2_describe_vpc_endpoints.json`, `ec2_describe_vpc_peering_connections.json`, `ec2_describe_transit_gateway_attachments.json` | EC2 API Reference, `API_<Operation>.html` under https://docs.aws.amazon.com/AWSEC2/latest/APIReference/ |
| `elbv2_describe_load_balancers.json`, `elbv2_describe_listeners.json`, `elbv2_describe_rules.json`, `elbv2_describe_target_groups.json`, `elbv2_describe_target_health.json`, `elbv2_describe_tags.json` | https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_DescribeTargetHealth.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_TargetDescription.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_DescribeTargetGroups.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_Action.html |
| `ecs_list_clusters.json`, `ecs_describe_clusters.json`, `ecs_list_services.json`, `ecs_describe_services.json` | https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_Service.html (`loadBalancers`, `networkConfiguration`) |
| `eks_list_clusters.json`, `eks_describe_cluster.json`, `eks_list_nodegroups.json`, `eks_describe_nodegroup.json` | Amazon EKS API Reference: `DescribeCluster`, `DescribeNodegroup` |
| `lambda_list_event_source_mappings.json` | https://docs.aws.amazon.com/lambda/latest/api/API_ListEventSourceMappings.html |
| `sqs_list_queues.json`, `sqs_get_queue_attributes.json` | https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_GetQueueAttributes.html (`RedrivePolicy`) |
| `rds_describe_db_instances.json`, `rds_describe_db_clusters.json`, `rds_describe_db_subnet_groups.json` | https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBInstance.html; default port per engine: https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_CreateDBInstance.html |
| `elasticache_describe_cache_clusters.json` | https://docs.aws.amazon.com/AmazonElastiCache/latest/APIReference/API_CreateCacheCluster.html (default `Port`) |
| `dynamodb_list_tables.json`, `dynamodb_describe_table.json` | Amazon DynamoDB API Reference: `DescribeTable` (`LatestStreamArn`) |
| `sns_list_topics.json` | Amazon SNS API Reference: `ListTopics` |
| `apigateway_get_rest_apis.json` | Amazon API Gateway REST API Reference: `GET /restapis` |
| `s3_list_buckets.json`, `s3_get_bucket_tagging.json` | Amazon S3 API Reference: `ListBuckets`, `GetBucketTagging` |
| `cloudformation_list_stacks.json`, `cloudformation_list_stack_resources.json` | https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_StackSummary.html, https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_ListStackResources.html, https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/using-cfn-nested-stacks.html, https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-resource-tags.html |
| `resourcegroupstaggingapi_get_resources.json` | https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html |
| `servicecatalog-appregistry_list_applications.json`, `servicecatalog-appregistry_get_application.json` | https://docs.aws.amazon.com/servicecatalog/latest/dg/API_app-registry_GetApplication.html (`applicationTag`); the `awsApplication` tag: https://docs.aws.amazon.com/servicecatalog/latest/arguide/ar-user-tags.html |

## Compute Optimizer (S5b judge (c), plan Task 38)

`compute_optimizer/` holds the documented response shapes of the five calls judge (c) makes with
the resource role (`tests/test_compute_optimizer.py`, through `Stubber`, which validates them
against botocore 1.45.3 `compute-optimizer/2019-11-01`). Values are made up (account
111122223333); timestamps are left out (optional in the model). API Reference pages read
22 Dec 2026:

| Files | API Reference |
|---|---|
| `get_enrollment_status_active.json`, `get_enrollment_status_inactive.json` | https://docs.aws.amazon.com/compute-optimizer/latest/APIReference/API_GetEnrollmentStatus.html (`status`: "Active \| Inactive \| Pending \| Failed") |
| `get_ec2_instance_recommendations.json` | https://docs.aws.amazon.com/compute-optimizer/latest/APIReference/API_GetEC2InstanceRecommendations.html |
| `get_auto_scaling_group_recommendations.json` | https://docs.aws.amazon.com/compute-optimizer/latest/APIReference/API_GetAutoScalingGroupRecommendations.html |
| `get_ecs_service_recommendations.json` | https://docs.aws.amazon.com/compute-optimizer/latest/APIReference/API_GetECSServiceRecommendations.html |
| `get_lambda_function_recommendations.json` (a 3,008 MB function: `Unavailable`, `Inconclusive`) | https://docs.aws.amazon.com/compute-optimizer/latest/APIReference/API_GetLambdaFunctionRecommendations.html; https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html |

## Regional NAT gateways (5b-MOVES PR A2)

`ec2_describe_nat_gateways_regional.json` is one regional NAT gateway as `DescribeNatGateways`
returns it, validated by `Stubber` against botocore 1.45.11 `ec2/2016-11-15` (its `NatGateway`
has `AvailabilityMode`, `AutoProvisionZones`, `AutoScalingIps` and `RouteTableId`; its
`NatGatewayAddress` has `AvailabilityZone`): no `SubnetId` ("You do not need to specify any
subnets when you choose regional availability"), `AvailabilityMode` `regional`, automatic zone
coverage, a route table of its own, and one address in each of two zones. The zonal file now
carries `"AvailabilityMode": "zonal"`. Pages read 1 Jan 2027:
https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NatGateway.html,
https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NatGatewayAddress.html,
https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeNatGateways.html and
https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateways-regional.html. The values are made
up; owner test T14 (ADR-023) compares the shape with a real regional NAT gateway.
