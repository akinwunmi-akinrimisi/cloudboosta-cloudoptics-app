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

Fields the collectors must drop (key pair name, instance profile, IP addresses, listener
certificates, an HTTP header condition value, task definition, SSH key, node role, descriptions)
are present on purpose, so the tests prove they do not reach `attrs`. Timestamp fields are left
out; they are optional in every model and the collectors never read them.
