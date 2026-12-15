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
| `ec2_describe_*` (16 files; `ec2_describe_instances_page1/2` are two pages joined by `NextToken`) | ec2 2016-11-15 | EC2 API Reference: `DescribeAvailabilityZones`, `DescribeVpcs`, `DescribeSubnets`, `DescribeRouteTables`, `DescribeInternetGateways`, `DescribeEgressOnlyInternetGateways`, `DescribeNatGateways`, `DescribeVpcEndpoints`, `DescribeVpcPeeringConnections`, `DescribeTransitGatewayAttachments`, `DescribeSecurityGroups`, `DescribeSecurityGroupRules`, `DescribeNetworkInterfaces`, `DescribeInstances`, `DescribeVolumes`, `DescribeAddresses` |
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
