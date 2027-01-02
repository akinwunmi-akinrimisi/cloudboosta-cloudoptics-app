# ADR-023: Application cost map on AWS: an opt-in map role, a provenance graph, customer-confirmed groups, AWS-icon diagrams, a fixed move catalogue and a reproducible architecture report

**Status:** Accepted 15 Dec 2026 (founder: "start cost map stage 1 on AWS"; other clouds are labelled "Incoming feature" until AWS is complete end to end). Decisions and amendments are under "Decisions at acceptance" below; the parts ADR-024 stage S5b builds early, and founder decision Q7 = A, are under "Decisions for S5b (17 Dec 2026; amendments proposed 20 Dec 2026)". Implements PRD v2 spec **MAP** (docs/15_prd_v2.md §6, stages 5a and 5b on AWS). DigitalOcean (5a) and Google Cloud / Azure (5c) get their own ADRs and reuse the graph, grouping, cost join, diagram and report described here.

## Context

The founder wants to:

- discover a customer's running AWS resources;
- work out how they connect;
- group them into applications or deployments;
- draw each one as a **standard AWS architecture diagram** with the official AWS Architecture Icons and group boxes (AWS Cloud > Region > VPC > Availability Zone > public or private subnet), with the monthly cost of every resource and application on it;
- suggest proven moves, scored on the six Well-Architected pillars.

Every application also gets an **architecture report**. It compares the current architecture with an optimised one and justifies every change. The whole feature is advisory and never changes anything (MAP AC8).

What exists today:

- **One stack.** `cloudoptics-access` (template 2.0.4, `infra/cloudformation/cloudoptics-access.yaml`, copied to `apps/site/public/cfn/`) creates two roles. `CloudopticsBillingReader` covers CE, Data Exports and the CUR bucket. `CloudopticsResourceReader` holds the inventory, metrics and Compute Optimizer permissions the recommendation rules use. In an Organization's management account, a StackSet (`resource-role.yaml`) gives member accounts the resource role. Both roles trust our broker role with the workspace's External ID (as built, the connection's: see the ADR-007 note of 31 Dec 2026). The broker gets its credentials through IAM Roles Anywhere (ADR-007, `connectors/aws.py`).
- **Quick-create link.** A new connection is made from a CloudFormation quick-create link (`access_quick_create_url`, `param_*` values). A stack that already exists is moved on to a new template with `stack_update_url`.
- **Inventory.** `inventory/scanner.py` scans each enabled Region, four at a time, every 12 hours (`inventory.poll`). It covers EC2 instances, EBS volumes and snapshots, Elastic IPs, NAT gateways with the route tables that point at them, load balancers with target groups and target health, and RDS instances. Results go to `resource` (RLS forced).
- **Bills.** CUR 2.0 is ingested hourly with `INCLUDE_RESOURCES=TRUE` and normalised to FOCUS. Usage cost per resource per day goes to `cost_resource_daily` (only rows with `ChargeCategory = Usage` and a non-empty `ResourceId`; `EffectiveCost`, so commitments are amortised).

PRD AC1 asks for an **opt-in second role** that reads settings only. The resource role is already created for every connection by the single stack (since 2.0.x), so billing-only is not strictly the default today; see open question Q1. This ADR leaves the resource role unchanged and adds a separate map role that is off by default.

Every API, permission, price and limit below comes from AWS documentation read on 15 Dec 2026 (Sources). Where the documentation could not settle a point, the point is listed under "Real-account test list" and must not ship as fact until it is checked.

---

## 1. Discovery: which APIs

### Options compared

| | Per-service Describe/List calls | AWS Resource Explorer | AWS Config (advanced query, relationships) |
|---|---|---|---|
| Cost to the customer | No charge for the calls themselves. Only the CloudWatch calls the report makes are billed (§10.1). | "offered at no additional charge" | $0.003 per continuous configuration item and $0.012 per periodic item (US East examples), plus rule evaluations. Charged from the moment recording starts. |
| On by default | Yes | Partly. An AWS-owned index "exists in every AWS Region" and returns "all tagged resources and supported untagged resources created after the immediate resource discovery release". Full results need an index in the customer's account. That index is created on first search once a service-linked role exists, which is a **write** we must not make. Cross-Region search needs an aggregator index and a view. | **No.** It needs a configuration recorder, and advanced query "does not support querying resources which have not been configured to be recorded". |
| Region coverage | Per Region; we loop over the enabled Regions | Per Region, or one aggregator per account | Per recorder, or an aggregator |
| What it returns | Full configuration: subnets, security groups, targets, listeners, route tables, VPC config | ARN, Region, type, service, owner and `Properties` (tags in every documented example). **No relationships.** Search "can return only the first 1,000 results". | Configuration plus recorded relationships, e.g. instance to ENI, SG, subnet and VPC; ALB to SG and subnet. NLB relationships are "NA". |
| Rate limits | EC2: token bucket per account per Region. Non-mutating calls have a bucket of 100 refilling at 20/s. "Unfiltered and unpaginated" calls get 50 refilling at 10/s, which applies to `DescribeInstances`, `DescribeNetworkInterfaces` and `DescribeSecurityGroups`. Lambda control plane: 15 requests/s across all APIs, not adjustable. | Search 5/s and other operations 3/s; neither can be increased | `SelectResourceConfig` returns at most 100 results per page; no `JOIN` |

### Decision

**Per-service Describe/List calls are the source of truth.** They are free, on by default, and the only option that returns the relationships a diagram needs.

- **Resource Explorer** is a completeness cross-check only. We call `ListResources` and `Search` against whatever index already exists and never create one. Resource types it finds that our collectors do not cover go to "What we couldn't see" with a count, e.g. "3 Step Functions state machines we don't draw yet".
- **AWS Config** is not used in v1. Most of our customers (5 to 100 people) won't record it, and we must not ask them to start paying for it. A later stage can read Config relationships where `SelectResourceConfig` shows a recorder already exists.

### Calls, by service

Every EC2 call passes `MaxResults` so it uses the larger token bucket. Throttling retries use botocore's `adaptive` mode, with the same four-Region concurrency the inventory uses.

| Service | Calls | What we keep |
|---|---|---|
| EC2 / VPC | `DescribeVpcs`, `DescribeSubnets`, `DescribeRouteTables`, `DescribeInternetGateways`, `DescribeEgressOnlyInternetGateways`, `DescribeNatGateways`, `DescribeVpcEndpoints`, `DescribeVpcPeeringConnections`, `DescribeTransitGatewayAttachments`, `DescribeSecurityGroups`, `DescribeSecurityGroupRules`, `DescribeNetworkInterfaces`, `DescribeInstances`, `DescribeVolumes`, `DescribeAddresses`, `DescribeAvailabilityZones`, `DescribeRegions` | Ids, CIDRs, AZ, state, type, architecture, tags, SG ids, ENI `interfaceType`, `requesterManaged`, `attachment`, `subnetId`, ENI `privateIpAddress`; VPC `isDefault`; subnet `mapPublicIpOnLaunch`; security group name; EBS size, IOPS and throughput; VPC endpoint service name; route state (active or blackhole) and gateway associations |
| ELBv2 | `DescribeLoadBalancers`, `DescribeListeners`, `DescribeRules`, `DescribeTargetGroups`, `DescribeTargetHealth`, `DescribeTags` | Scheme, type, AZs and subnets, SGs, listener ports, rule conditions (host and path) and actions, targets |
| RDS | `DescribeDBInstances`, `DescribeDBClusters`, `DescribeDBSubnetGroups`, `ListTagsForResource` | Class, engine, `MultiAZ`, AZ, subnet group, SGs, storage type, an instance's cluster identifier (master user name is dropped) |
| ElastiCache | `DescribeCacheClusters`, `DescribeReplicationGroups`, `DescribeCacheSubnetGroups`, `DescribeServerlessCaches`, `ListTagsForResource` | Node type, engine, AZs, subnet group, SGs |
| ECS | `ListClusters`, `DescribeClusters`, `ListServices`, `DescribeServices` | Launch type, desired count, status, scheduling strategy, `loadBalancers`, `networkConfiguration` (subnets, SGs) |
| EKS | `ListClusters`, `DescribeCluster`, `ListNodegroups`, `DescribeNodegroup` | VPC config, cluster version, node group instance types, subnets, AMI type, capacity type and scaling configuration |
| Lambda | `ListEventSourceMappings` only (event source ARN to function ARN). Functions themselves come from the bill, tags and Resource Explorer; see §2.3. | Function ARN, event source ARN, mapping state |
| API Gateway | `apigateway:GET` limited to the list paths for REST APIs, HTTP APIs and VPC links (§2) | Ids, names, endpoint type |
| S3 | `ListBuckets` (`s3:ListAllMyBuckets`), which returns `BucketRegion`, plus `GetBucketTagging` | Name, Region, tags |
| DynamoDB | `ListTables`, `DescribeTable` | Billing mode, size, indexes, stream ARN |
| SQS / SNS | `ListQueues`, `GetQueueAttributes` (only `QueueArn` and `RedrivePolicy`), `ListTopics` | Queue to dead-letter-queue edges |
| Route 53 | `ListHostedZones` | Zone names and counts only |
| CloudFormation | `ListStacks`, `ListStackResources` | Stack name, status, logical-to-physical resource ids, and `ParentId`/`RootId` (the nested-stack roll-up, T3) |
| Tagging / myApplications | `tag:GetResources` (ARN and tags; untagged resources are not returned), `servicecatalog:ListApplications`, `servicecatalog:GetApplication` | `awsApplication` tag values and application names |
| Resource Explorer | `ListResources`, `Search` | Completeness counts only |

**Not called** because the documented response can carry secrets or personal data. Each one has its "What we couldn't see" line.

| Call | Why we leave it out |
|---|---|
| `lambda:ListFunctions`, `GetFunction`, `GetFunctionConfiguration` | The response includes `Environment.Variables`. |
| `ecs:DescribeTaskDefinition` | Container `environment` values. |
| `ec2:DescribeInstanceAttribute` and `DescribeLaunchTemplateVersions` | User data. |
| `cloudfront:ListDistributions` and `GetDistributionConfig` | Origin `CustomHeaders`, "HTTP header names and values that CloudFront adds", which are often used as a shared secret. |
| `route53:ListResourceRecordSets` | Record contents. |
| `sns:ListSubscriptions*` | Subscription endpoints, i.e. email addresses and phone numbers. |
| `cloudformation:DescribeStacks` and `GetTemplate` | Parameter values that are not `NoEcho`, outputs, and template bodies. |
| `apigateway:GET` on `/apikeys` | `GetApiKeys` has `includeValues`. |

Q2 asks the founder whether to allow Lambda and CloudFront with field stripping.

**Region scope.** We scan the enabled Regions (`DescribeRegions`) that had any cost in the last 35 days in `cost_daily`, plus the stack Region. This cuts about 17 Regions × 40 calls down to the handful a startup actually uses. A Region with resources but no cost (free tier) is caught by the Resource Explorer cross-check and listed. The stack Region is always us-east-1, and the code hard-codes it (`costmap/discovery.py` `HOME_REGION`, beside `connectors/aws.py` `STACK_REGION`; the access template's `Rules` refuse any other Region, `infra/cloudformation/cloudoptics-access.yaml` `InUsEast1`): the access stack creates the CUR 2.0 export, and AWS Data Exports has a single endpoint, in US East (N. Virginia) us-east-1 (AWS General Reference, "AWS Billing and Cost Management endpoints and quotas", https://docs.aws.amazon.com/general/latest/gr/billing.html, read 31 Dec 2026).

## 2. The map role and how the customer opts in

### Separate role, or extra statements on the resource role?

| | Separate `CloudopticsMapReader` role (chosen) | Conditional statements on `CloudopticsResourceReader` |
|---|---|---|
| Turn off | Update the stack with `EnableApplicationMap=false` and the role is deleted | The policy shrinks, but the role stays |
| Customer audit | CloudTrail shows the role session name `CloudopticsMapReader`, so map reads are visible on their own | Mixed with inventory reads |
| Blast radius | The inventory role keeps its narrow policy | One role holds both |
| Our code | One more `assume()` per account per scan, with the same External ID | None |

**Decision:** a separate role in the same `cloudoptics-access` stack. It is created only when the new parameter `EnableApplicationMap` is `"true"` (default `"false"`, CloudFormation `Conditions` on the role resource). This ships as template **2.1.0**. (Later versions keep the map role: 2.2.0 adds the split cost data parameter, 2.3.0 the scaling reads on the map role (ADR-024), 2.4.0 one budgets read on the billing role (ADR-026). On 31 Dec 2026 the template in the repository is 2.4.0 and the version customers are sent is 2.3.0, `access_template_published`.) `resource-role.yaml` gets the same parameter, and the StackSet passes it on so member accounts follow the management account's choice. A new stack, rather than a parameter, was rejected because it adds a third thing for the customer to keep up to date.

### Opt-in flow

1. Application map page (admins only) > **Turn on the application map**. A dialog lists in plain words what the role reads, what it never reads (the deny list below), what we couldn't see without it, and that nothing is ever changed.
2. **New connection:** the quick-create link carries `param_EnableApplicationMap=true` (documented quick-create format). **Existing connection:** the link opens the stack's update page with the published template's `templateURL` (`stack_update_url` with `cfn_access_template_url`; 2.1.0 when this was written, 2.3.0 on 31 Dec 2026). The customer sets **EnableApplicationMap** to `true` and ticks the IAM acknowledgement (CAPABILITY_NAMED_IAM). The page explains this because update pages can't be pre-filled the way quick-create links can (real-account test T1).
3. The `Setup` custom resource reports `MapRoleArn` in its callback. **Check access** then assumes the role and calls `ec2:DescribeVpcs` (MaxResults 5) in the stack Region, us-east-1 (`costmap/access.py` `CHECK_REGION`; why us-east-1: "Region scope" in §1). On success the connection's `map_access` becomes `on` (the name the code uses; "Decisions at acceptance" replaced the planned `capabilities.map` flag).
4. The ADR-022 connect invite can carry the same request ("also turn on the application map"), with the same session rules.
5. Turning it off is the same update with `false`. We stop the map jobs on the next AccessDenied and keep the existing maps marked "stale since …" until the workspace deletes them.

### Proposed policy (template 2.1.0, `MapRole`)

```yaml
MapRole:
  Type: AWS::IAM::Role
  Condition: MapEnabled            # EnableApplicationMap == "true"
  Properties:
    RoleName: CloudopticsMapReader
    Description: Read-only resource configuration for the Cloudoptics application map. No data, no secrets, no writes.
    MaxSessionDuration: 3600
    AssumeRolePolicyDocument:      # same trust as the other two roles
      Version: "2012-10-17"
      Statement:
        - Effect: Allow
          Principal: { AWS: !Ref CloudopticsPrincipalArn }
          Action: sts:AssumeRole
          Condition: { StringEquals: { sts:ExternalId: !Ref ExternalId } }
    Policies:
      - PolicyName: cloudoptics-map-read
        PolicyDocument:
          Version: "2012-10-17"
          Statement:
            - Sid: NetworkAndCompute
              Effect: Allow
              Action:
                - ec2:DescribeRegions
                - ec2:DescribeAvailabilityZones
                - ec2:DescribeVpcs
                - ec2:DescribeSubnets
                - ec2:DescribeRouteTables
                - ec2:DescribeInternetGateways
                - ec2:DescribeEgressOnlyInternetGateways
                - ec2:DescribeNatGateways
                - ec2:DescribeVpcEndpoints
                - ec2:DescribeVpcPeeringConnections
                - ec2:DescribeTransitGatewayAttachments
                - ec2:DescribeSecurityGroups
                - ec2:DescribeSecurityGroupRules
                - ec2:DescribeNetworkInterfaces
                - ec2:DescribeInstances
                - ec2:DescribeVolumes
                - ec2:DescribeAddresses
                - elasticloadbalancing:DescribeLoadBalancers
                - elasticloadbalancing:DescribeListeners
                - elasticloadbalancing:DescribeRules
                - elasticloadbalancing:DescribeTargetGroups
                - elasticloadbalancing:DescribeTargetHealth
                - elasticloadbalancing:DescribeTags
                - ecs:ListClusters
                - ecs:DescribeClusters
                - ecs:ListServices
                - ecs:DescribeServices
                - eks:ListClusters
                - eks:DescribeCluster
                - eks:ListNodegroups
                - eks:DescribeNodegroup
                - lambda:ListEventSourceMappings
              Resource: "*"
            - Sid: DataStoresConfigurationOnly
              Effect: Allow
              Action:
                - rds:DescribeDBInstances
                - rds:DescribeDBClusters
                - rds:DescribeDBSubnetGroups
                - rds:ListTagsForResource
                - elasticache:DescribeCacheClusters
                - elasticache:DescribeReplicationGroups
                - elasticache:DescribeCacheSubnetGroups
                - elasticache:DescribeServerlessCaches
                - elasticache:ListTagsForResource
                - dynamodb:ListTables
                - dynamodb:DescribeTable
                - s3:ListAllMyBuckets
                - s3:GetBucketLocation
                - s3:GetBucketTagging
                - sqs:ListQueues
                - sqs:GetQueueAttributes
                - sns:ListTopics
                - route53:ListHostedZones
              Resource: "*"
            - Sid: ApiGatewayListsOnly
              Effect: Allow
              Action: apigateway:GET
              Resource:
                - !Sub "arn:${AWS::Partition}:apigateway:*::/restapis"
                - !Sub "arn:${AWS::Partition}:apigateway:*::/apis"
                - !Sub "arn:${AWS::Partition}:apigateway:*::/vpclinks"
            - Sid: GroupingSignals
              Effect: Allow
              Action:
                - cloudformation:ListStacks
                - cloudformation:ListStackResources
                - tag:GetResources
                - servicecatalog:ListApplications
                - servicecatalog:GetApplication
                - resource-explorer-2:ListResources
                - resource-explorer-2:Search
                - resource-explorer-2:GetView
                - resource-explorer-2:ListViews
              Resource: "*"
            # Belt and braces: nothing here is allowed above, but an explicit Deny
            # still wins if someone later attaches a broad policy such as ViewOnlyAccess.
            - Sid: NeverDataOrSecrets
              Effect: Deny
              Action:
                - s3:GetObject*
                - s3:ListBucket*
                - s3:ListMultipartUploadParts
                - dynamodb:GetItem
                - dynamodb:BatchGetItem
                - dynamodb:Query
                - dynamodb:Scan
                - dynamodb:GetRecords
                - dynamodb:ExportTableToPointInTime
                - secretsmanager:GetSecretValue
                - ssm:GetParameter*
                - kms:Decrypt
                - lambda:GetFunction*
                - lambda:ListFunctions
                - ecs:DescribeTaskDefinition
                - ec2:DescribeInstanceAttribute
                - ec2:DescribeLaunchTemplateVersions
                - ec2:GetLaunchTemplateData
                - ec2:GetConsoleOutput
                - ec2:GetConsoleScreenshot
                - ec2:GetPasswordData
                - cloudformation:GetTemplate
                - cloudformation:DescribeStacks
                - cloudfront:ListDistributions
                - cloudfront:GetDistribution*
                - route53:ListResourceRecordSets
                - sns:ListSubscriptions*
                - sns:GetSubscriptionAttributes
                - sqs:ReceiveMessage
                - logs:GetLogEvents
                - logs:FilterLogEvents
              Resource: "*"
            - Sid: NeverApiKeys
              Effect: Deny
              Action: apigateway:GET
              Resource: !Sub "arn:${AWS::Partition}:apigateway:*::/apikeys*"
```

Metrics for the report (§10.1) are read with the existing `CloudopticsResourceReader` (`cloudwatch:GetMetricData`, `cloudwatch:ListMetrics`, both access level Read/List, `Resource: "*"`). The map role does not duplicate them. Prices come from the Price List API, called from **our own** AWS account, so the customer's role needs no pricing permission.

**CI guards.** `tests/test_cfn_map_role.py`:

- the 2.1.0 template, the `apps/site/public/cfn` copy and `resource-role.yaml` all hold the same `cloudoptics-map-read` statements;
- no allowed action is matched by a deny pattern;
- every allowed action is in `docs/aws-map-permissions.md`, where each action carries its Service Authorization Reference link;
- no wildcard verbs (`Describe*`, `Get*`, `List*`) appear in an Allow.

The `apigateway` list paths must be checked against the API Gateway Service Authorization Reference resource types in stage 1 (T2).

### Comparison with the AWS managed `ViewOnlyAccess`

`ViewOnlyAccess` (job function policy, version 50, edited 9 Dec 2026) grants "permissions to view resources and basic metadata across all AWS services". We don't use it.

- **It reads things we refuse to read:**
  - `lambda:List*` (environment variables)
  - `ecs:Describe*` (task-definition environment)
  - `ec2:DescribeInstance*` (matches `DescribeInstanceAttribute`, i.e. user data)
  - `ec2:DescribeLaunchTemplateVersions` (user data)
  - `route53:List*` (record contents)
  - `cloudfront:List*` (origin custom headers)
  - `s3:ListBucket` (object key names)
- **It lacks calls we need:** `elasticloadbalancing:DescribeRules`, `tag:GetResources`, `s3:GetBucketLocation`, `resource-explorer-2:Search`, `servicecatalog:GetApplication`.
- **It changes under us.** It is versioned by AWS and changes without notice (v50), so the customer could not review a fixed list.
- **The alternatives are worse.** `SecurityAudit` is broader still: it adds `cloudformation:GetTemplate`, `lambda:GetFunctionConfiguration` and `secretsmanager:ListSecrets`. `ReadOnlyAccess` reads data outright (`s3:Get*`, `dynamodb:Query`/`Scan`, `ssm:Get*`, `sqs:Receive*`).

## 3. Topology inference: the graph

### What configuration tells us, and how reliably

| Relationship | Source field | Reliability |
|---|---|---|
| ENI to subnet, VPC, AZ and SGs; ENI to its owner | `NetworkInterface.subnetId`, `vpcId`, `availabilityZone`, `GroupSet`, `attachment`, `interfaceType` (`lambda`, `load_balancer`, `nat_gateway`, `vpc_endpoint`, `api_gateway_managed`, `efs`, `transit_gateway`, …), `requesterManaged` | Exact (config) |
| Instance to subnet, SGs and volumes | `DescribeInstances` and `DescribeVolumes` attachments | Exact |
| Subnet public or private | Route table association. A subnet is **public** if its table has a route to an `igw-`. **Private** if not, and it has a route to a NAT. **Isolated** if it has no route outside the VPC. Unassociated subnets use the VPC's main table. These are the definitions in the VPC guide. | Exact (derived) |
| Route table to NAT, IGW, peering, transit gateway or endpoint | `Routes[].NatGatewayId`, `GatewayId`, `VpcPeeringConnectionId`, `TransitGatewayId`; gateway endpoints show as prefix-list routes | Exact |
| ALB/NLB to listeners, rules, target groups and targets | `DescribeListeners`, `DescribeRules`, `DescribeTargetHealth` (`Target.Id` is an instance id, IP or Lambda ARN) | Exact. IP targets are matched to ENIs by private IP within the VPC. |
| ECS service to ALB target group, subnets and SGs | `DescribeServices.loadBalancers`, `networkConfiguration` | Exact |
| RDS / ElastiCache to subnets and SGs | DB or cache subnet group, `VpcSecurityGroups` | Exact for placement. The AZ is exact for the primary; a Multi-AZ standby AZ comes from `SecondaryAvailabilityZone`. |
| Lambda to SQS, DynamoDB stream or Kinesis | `ListEventSourceMappings` | Exact |
| SQS to its dead-letter queue | `RedrivePolicy.deadLetterTargetArn` | Exact |
| Security group references (SG A allows SG B) | `DescribeSecurityGroupRules.ReferencedGroupInfo` | **Permitted, not observed.** Drawn as a dotted "allowed" edge only between resources in the same group. |
| App to database or cache (which instances talk to the RDS endpoint) | Inferred from SG references (instance SG allowed into the DB SG on the DB port) | **Inferred.** Confidence "medium". |
| Lambda VPC placement | Only from `GetFunctionConfiguration.VpcConfig`, which we don't call (§1). Lambda ENIs (`interfaceType = lambda`) prove *a* function uses a subnet but are shared between functions. | **Not visible**; "What we couldn't see" |
| CloudFront to its origin; API Gateway to its integrations; SNS to its subscribers | Calls not made (§1) | **Not visible** |
| Actual traffic: who calls whom, how much, the NAT byte split by destination | Needs **VPC Flow Logs**. Reachability Analyzer and all of the above model configuration; AWS states it "does not send packets or analyze the data plane". | **Not visible.** Out of scope (PRD §9: "requiring traffic logs"). |

### Graph model

- **Nodes** `(node_id, kind, arn, native_id, account_id, region, az, vpc_id, subnet_id, name, tags, cfn_stack, attrs)`. `kind` is a closed enum: `ec2_instance`, `ebs_volume`, `alb`, `nlb`, `target_group`, `nat_gateway`, `igw`, `vpce_gateway`, `vpce_interface`, `rds_instance`, `rds_cluster`, `elasticache`, `lambda`, `ecs_service`, `eks_cluster`, `eks_nodegroup`, `apigw_rest`, `apigw_http`, `cloudfront`, `s3_bucket`, `dynamodb_table`, `sqs_queue`, `sns_topic`, `route53_zone`, `other`. `attrs` keeps only allow-listed fields.
- **Group nodes** `aws_cloud`, `account`, `region`, `vpc`, `az`, `subnet_public`, `subnet_private`, `subnet_isolated`, `asg`. Containment is a tree, so every resource has exactly one parent group.
- **Edges** `(src, dst, kind, provenance, evidence, confidence)`.
  - `kind`: `routes_to`, `targets`, `attached`, `member_of`, `invokes` (event source), `dlq`, `allowed` (SG), `uses` (inferred dependency).
  - `provenance`, which decides styling and whether the planner may rely on the edge:

    | Value | Meaning | Example | Style |
    |---|---|---|---|
    | `config` | Read verbatim from a field | `TargetHealth` | Solid |
    | `derived` | Computed deterministically from config | Subnet public because it routes to an IGW | Solid |
    | `inferred` | Rule-based guess | SG reference to DB port | Dashed |
    | `customer` | Added or confirmed by the customer | | Solid, with a person badge |
    | `bill` | Only seen on the bill | | Dotted, no edges |

  - `evidence` holds the API, response path and snapshot id, e.g. `elbv2:DescribeTargetHealth#TargetHealthDescriptions[3].Target.Id@snap_…`.
- **Snapshots** are immutable. A discovery run writes a new snapshot, so the report can always point at the exact graph it used.

## 4. Grouping

Signals are applied in priority order. The first signal that claims a resource wins, and later signals can only add resources that are still unclaimed.

1. **myApplications.** The `awsApplication` tag, whose value is the application ARN. AWS applies it automatically to resources added through myApplications. The name comes from `servicecatalog:GetApplication`. AppRegistry "is no longer open to new customers", so this signal mostly helps older accounts.
2. **CloudFormation stack.** Use the `aws:cloudformation:stack-name` tag, which CloudFormation adds itself ("propagation … varies by resource type"), plus `ListStackResources` for resources the tag misses. Nested stacks roll up to their root stack (T3). Stacks named `cloudoptics-*`, CDK bootstrap and StackSet instances are excluded.
3. **Tags.** An ordered, per-workspace list of application keys (default `app`, `application`, `service`, `project`, `product`) and environment keys (`env`, `environment`, `stage`). The group key is `(app value, env value)`, so `shop/prod` and `shop/dev` are separate applications that are linked to each other.
4. **Network components.** Connected components over `config` and `derived` edges of kinds `targets`, `attached`, `invokes` and `dlq`, plus `inferred` `uses` edges. Shared infrastructure nodes (VPC, subnets, IGW, NAT, endpoints, transit gateway) are left out, so a VPC does not become one giant component. Each component gets a suggested name from its most common `Name` tag prefix or its load balancer name.
5. **Leftovers** go to "Not in an application", per account and Region.

**Shared resources.**

- **Which resources are shared.** A resource used by more than one application is marked `shared`. That includes:
  - NAT gateways, IGWs and interface endpoints in a VPC that more than one application uses;
  - an ALB whose target groups belong to different applications;
  - a database reached through SG rules from two applications.
- **How they are drawn and grouped.** A shared resource appears in every application's diagram with a dashed outline and "shared: $x of $y". It belongs to a synthetic "Shared – vpc-…" group, which has its own page.
- **How their cost is split** (`allocation_rule`, versioned and shown on hover):

  | Resource | Split |
  |---|---|
  | ALB | By `RequestCount` per target group (the ALB metric has a `TargetGroup` dimension) |
  | NAT | By the number of running ENIs per application in the subnets routed to it (estimate, marked) |
  | Everything else | Evenly |

  The customer can override the split per resource. When split cost allocation data for networking is turned on (§5), NAT is split using AWS's own figures instead.

**AI and confirmation (AC2).**

- An optional naming step may suggest group names and merges ("these two components look like one app"). It runs under the same evidence-pack and validator rules as the report narrative (§10.4).
  - **Decision (16 Dec 2026, founder, F1): no AI naming.** Customer resource names, tags and stack names are never sent to an outside model for naming. Groups take their names from rules only (application tag values, stack names, load balancer names, `Name` tag prefixes) and people rename them. Stage 2 builds no naming module, flag or migration. See §10.4.
- Nothing becomes an application until an admin or member **confirms** it.
- A confirmed group is saved as **membership rules** (tag rule, stack, component seed, explicit includes and excludes), not as a frozen list, so new resources fall into place on the next run. A change still shows as "new since you confirmed".
- `map_group.confirmed_without_edit` feeds the stage 5a exit gate (80% confirmed without edits).
  - **Decision (16 Dec 2026, founder, F2): how the gate is counted.** Score = suggestions confirmed without edit / decided suggestions, where decided = confirmed (with or without edits) + rejected. A merge counts as an edit: the groups merged away are rejected (`merged_into` set) and the target is marked edited. Suggestions nobody has decided on are left out. Manual groups (never suggested) and shared groups (infrastructure) do not count. `costmap/gate.py` computes it; stage 4 reports it.

**Four questions (AC3)**, per confirmed application:

| Question | Answers |
|---|---|
| Is it live? | live / pre-launch / internal / not used |
| How long can it be down? | minutes / hours / a day / longer |
| How sensitive is its data? | public / internal / personal / payment or health |
| When is it busiest? | business hours in a chosen time zone / evenings / around the clock / unknown |

The answers gate moves (§6). Until they are given, the report shows only moves marked `safe_without_answers`.

## 5. Per-resource cost join

Input: `cost_resource_daily`, which holds `Usage` rows with a non-empty `ResourceId` and amortised `EffectiveCost`.

**The column.** The CUR 2.0 data dictionary defines `line_item_resource_id`: "this column contains the ID of the resource that you provisioned … This field is blank for usage types that aren't associated with an instantiated host, such as data transfers and API requests, and line item types such as discounts, credits, and taxes." FOCUS `ResourceId` is "Identifier assigned to a resource by the provider."

**Documented forms:**

| Resource | Form in the bill |
|---|---|
| EC2 instance | `i-…` |
| NAT gateway | The full ARN `arn:aws:ec2:region:acct:natgateway/nat-…`, not the bare id |
| S3 bucket | The bucket name. On `S3Prefix` lines it is a prefix ARN. |
| ELB, EBS, RDS, Lambda, DynamoDB, CloudFront | No official format reference found. Matching must accept both forms, and real-account test T4 pins them. |

**Algorithm.** For every discovered node, build its join keys: the ARN, the native id (the last segment after `/` or `:`), the bucket name for S3, and the ARN prefix for prefix lines. Then match each `(account_id, resource_id)` from the bill, in this order:

1. exact ARN;
2. exact native id within the same account and Region;
3. S3 prefix ARN to its bucket.

The result is `map_cost` rows of `(snapshot, node, period, usage_type_group, cost_usd)`.

- `usage_type_group` is one of `compute`, `storage`, `data_processing`, `data_transfer`, `requests` or `other`, mapped from `usage_type` by a versioned table. NAT `…-Bytes` usage is classed as `data_processing`. NAT hours and NAT bytes both carry the NAT ARN, so both land on the NAT node.
- An EBS volume's cost rolls up to the instance it is attached to, shown as a child line ("+ $14 storage"). Stage 3: the volume keeps its own `map_cost` rows and membership; the screen shows it once, as the child of its instance when both are in the application, and the application total counts it once.

**Period.** Costs are shown as "last 30 days" (complete days, matching the overview) in the viewer's currency through the existing FX path. A note says "billed in USD; converted at …". Stage 3 pins this down (see "Decisions for stage 3", period and FX): the last 30 *complete* days, which differ from the Overview's month to date, and the screen says so.
*Amended 24 Dec 2026 (PRD v2 CUR AC7, review B1 and B2):* a blended period rate gave a resource billed on one day another day's rate. The server now converts each part of the bill over the days its money came from (`costmap/local.py`: the resource's own bill rows per usage group, the account and Region's data transfer, the account's charge category, else the whole bill), each day at that day's rate, sums unrounded and rounds once, half to even, to the currency's minor unit. A table's rows and a diagram's badges are shared out with their total on the server (the #149 rule, which moved there from the web), and each box is the sum of the shared-out badges inside it. Responses carry these as `…Shown` (`ShownMoney`); the web lays them out and never multiplies or rounds. `fx` (the spend-weighted period rate) stays for words only ("average about … per $") and for the deployment advice's ranges until they move to the same rule.

**Edge cases.**

- **Data transfer.** The data dictionary says the id is blank for data transfer. The "Understanding data transfer charges" page says you see `DataTransfer-Regional-Bytes` lines "for each resource metered". The docs disagree, so we handle both. With an id, the cost goes on the resource as a `data_transfer` line. Without one, it goes to the Region box as "Data transfer not tied to a resource" and is not shared out to applications in v1.
- **No id** (API requests, support, tax, credits, fees). These are reported as "Not tied to a resource". The diagram footer always reconciles:
  - application costs + shared + not in an application + not tied to a resource = account total for the period;
  - a test enforces the identity to within 1% (the PRD accuracy bar). This is a consistency check, not proof of attribution: every bucket is derived from the same bill, so the identity holds by construction whenever no line is lost or counted twice. It catches dropped or double-counted lines, never cost put on the wrong application. Attribution is checked separately against hand-computed per-application totals (stage 3: `test_application_totals_hand_computed_three_tier_with_alb_and_nat`), and on real accounts by owner tests T4 and T9.
- **Costed but not discovered.** A resource id on the bill with no node (a resource deleted mid-period, a Region not scanned, a service not covered) is listed in "What we couldn't see" with its cost. Large ones are flagged.
- **Discovered but not costed.** Shown as "$0 in the last 30 days" (free tier, stopped, or new); the stage 3 screen words it "No cost in the last N days".
- **Containers.** ECS on EC2 and EKS cost sits on the instances. Our export sets `INCLUDE_SPLIT_COST_ALLOCATION_DATA = FALSE`. Split cost allocation data would add task and pod lines and NAT/EC2/peering networking splits (`split_line_item_parent_resource_id`), but it needs Cost Management preferences and an export change (Q5). Until then, container cost per service is "could not split". Stage 3 offers the change as a guided, optional opt-in (founder Q5, below): template 2.2.0's `IncludeSplitCostAllocationData` parameter, the console preference, and an optional NAT gateway policy; the screen is Applications > "Container and NAT gateway costs from AWS (optional)".

## 6. Move catalogue v1

The catalogue is **versioned code**: `apps/api/src/cloudoptics/costmap/moves/*.yaml`, loaded and validated by Pydantic, with the version recorded on each report. Each move declares:

- `id` and a plain-words title;
- a `detect` predicate over graph + cost + metrics;
- `requires` (answers or facts) and `conflicts_with` (other move ids);
- a `saving` formula over Price List prices and billed usage;
- `pillars` (six signed effects, −2 to +2, each with a one-line reason);
- `wa_bp` (Well-Architected best-practice ids);
- `sources` (AWS URLs);
- `confidence_rules`;
- `steps` (console steps), `iac` (CloudFormation/Terraform snippet templates) and `rollback`;
- `safe_without_answers`.

Pillar order everywhere is **Operational excellence, Security, Reliability, Performance efficiency, Cost optimisation, Sustainability**. Well-Architected ids are the ones the framework uses since its 16 Nov 2026 consolidation ("The six individual pillar whitepapers have been consolidated into a single unified AWS Well-Architected Framework document"). Several cost and sustainability ids changed then, and the old ones must not be used.

| # | Move | Detection (config + cost) | Saving formula | Pillars (OE, Sec, Rel, Perf, Cost, Sus) | WA ids | Key AWS claim |
|---|---|---|---|---|---|---|
| M1 | Gateway endpoint for S3/DynamoDB instead of NAT | VPC whose private route tables send `0.0.0.0/0` to a NAT, with no S3 (or DynamoDB) gateway endpoint (no prefix-list route), and S3 buckets or DynamoDB tables in the same Region in the application | Upper bound = NAT `data_processing` cost. The S3/DynamoDB share is unknown without flow logs, so confidence is **low** and a range is shown. Confidence rises to **high** with split cost allocation networking data. | 0, +1, 0, 0, +2, +1 | COST04-BP03, SEC05-BP02 | "There is no additional charge for using gateway endpoints." |
| M2 | gp2 to gp3 | EBS `VolumeType = gp2` | size × (gp2 − gp3 price per GB-month), minus extra gp3 IOPS/throughput priced when gp2's size-based baseline exceeds gp3's included 3,000 IOPS / 125 MiB/s | 0, 0, 0, +1, +1, 0 | COST06-BP02 | "gp3 volumes offer a 20 percent lower price per GiB than … gp2." Changed with Elastic Volumes "without interrupting your Amazon EC2 instances." |
| M3 | Graviton for EC2 | Running x86 instance in a family with a Graviton equivalent priced in the Region (Price List). Precondition: answers given. Conflict: M8 (schedule first) | hours × (x86 − Graviton on-demand price), same size | −1 (rebuild and test), 0, 0, 0/+1, +2, +2 | COST06-BP02, SUS03-BP04, PERF02-BP03 | Graviton instances "cost up to 20% less than comparable x86-based Amazon EC2 instances" and use "up to 60% less energy". |
| M4 | Graviton for RDS / ElastiCache | Instance class has a `…g` equivalent in the Region | Same as M3 with RDS/ElastiCache prices | −1, 0, 0, 0, +1, +2 | COST06-BP02, SUS03-BP04 | Graviton page; ElastiCache features |
| M5 | Lambda on arm64 | x86 Lambda GB-second usage on the bill (usage-type split T5) | x86 GB-s cost × (1 − arm64 price / x86 price) from Price List | −1, 0, 0, 0/+1, +1, +1 | SUS03-BP04 | "up to 34% better price/performance … 20% lower cost" (2021 announcement) |
| M6 | Remove an inactive NAT gateway | NAT with `BytesOutToDestination` Sum = 0 for 30 days (Trusted Advisor "Inactive NAT Gateways" definition), or no route table points at it | NAT hourly cost from the bill | 0, +1, 0, 0, +2, +1 | COST03-BP02 | Trusted Advisor: "no data (0 bytes) was processed in the last 30 days" |
| M7 | One NAT gateway instead of one per AZ (non-live only) | ≥ 2 NATs in a VPC used only by applications answered not live, or down-time "a day" or longer. **Never** for live apps with low tolerance. | (n − 1) × NAT hourly cost, minus the inter-AZ data transfer added (estimate) | 0, 0, −1, 0, +1, +1 | COST08-BP03 | Reliability trade-off from the NAT guide (see M11) |
| M8 | Dev/test schedule | Application env tag dev/test/staging, or answered pre-launch/internal, with EC2/RDS running all hours (≥ 95% of hours on the bill) | compute cost × (1 − scheduled hours / 730). RDS: storage still billed; a stopped instance restarts after 7 days. | −1, 0, 0, 0, +2, +2 | COST08-BP03, SUS02-BP02 | Instance Scheduler: "up to 70% cost savings … (weekly utilization reduced from 168 hours to 50 hours)" |
| M9 | Consolidate ALBs | ≥ 2 ALBs in the same VPC and application (or group), each with low `ConsumedLCUs`, and combined rules ≤ 100 and target groups ≤ 100 (ALB quotas) | (n − 1) × ALB hourly price; LCU roughly unchanged | −1, 0, −1 (shared blast radius), 0, +1, +1 | COST06-BP04 (shared resources) | ALB quotas page; ELB pricing |
| M10 | Remove an idle load balancer | `RequestCount` < 100/day for 7 days and no healthy targets (Trusted Advisor definition, applied to ALB/NLB too) | LB hourly + LCU cost from the bill | 0, +1, 0, 0, +2, +1 | COST03-BP02 | Trusted Advisor "Idle Load Balancers" |
| M11 | **Costs more:** a NAT gateway per AZ for a live app | Live application, down-time "minutes" or "hours", private subnets in ≥ 2 AZs routed to one NAT | **Added** cost: (AZs − 1) × NAT hourly price. Shown as "+$x/month". | 0, 0, +2, 0, −1, 0 | REL10-BP01 | "If … the NAT gateway's Availability Zone is down, resources in the other Availability Zones lose internet access. To improve resiliency, create a NAT gateway in each Availability Zone" |
| M12 | **Costs more:** Multi-AZ for a single-AZ live production database | `rds_instance.MultiAZ = false`, application live, down-time "minutes" or "hours" | **Added:** Multi-AZ price − Single-AZ price for the class and storage (Price List `deploymentOption`) | +1, 0, +2, 0, −1, −1 | REL10-BP01, REL09-BP01 | "Deploy and operate all production workloads in at least two Availability Zones" (risk if not done: High) |

**Not repeated here.** Unattached EBS, unassociated EIPs and idle EC2 are already recommendation rules R1–R10 (`analysis/`). The map shows those findings on the resource nodes and links to them rather than duplicating them. Savings Plans and RIs stay with R8.

**Answer gates.**

- No move that lowers Reliability (M7, M9) is proposed for a live application whose down-time answer is "minutes" or "hours".
- M3/M4/M5 are never `safe_without_answers`, because they need a rebuild.
- M11/M12 appear only for live applications (AC6).
- Data sensitivity "personal" or "payment or health" adds a Security note to any move that changes network paths.

## 7. Diagram rendering

### Icons and terms

- **Package.** AWS Architecture Icons, `Icon-package_07312026` (release Q3 2026, file dated 31 Jul 2026; served with `Last-Modified: Thu, 06 Aug 2026`). Download URL: https://d1.awsstatic.com/onedam/marketing-channels/website/public/shared/architecture-icon-release/Icon-package_07312026.5846e92413caa21490223536cc97f1269e44fa92.zip, SHA-256 `d2d166c4…dc6526`. "Architecture icon packages are released on a quarterly basis: Q1 (end of January), Q2 (end of April), and Q3 (end of July). No releases occur in Q4."
- **Terms, quoted exactly** from https://aws.amazon.com/architecture/icons/: "We allow customers and partners to use these toolkits and assets to create architecture diagrams." … "You can also put icons in materials like whitepapers, presentations, data sheets, and posters."
  - The page has no other licence. The zip contains no licence file.
  - The same page lists third-party diagramming tools (draw.io, Cloudcraft, Cloudviz.io, Lucid and others) that ship the icons to their own users.
- **AWS Trademark Guidelines** (updated 5 Nov 2026):
  - "You will not alter the logo images in any manner, including but not limited to changing the proportion, color, or font";
  - "You will not display the AWS Marks in any manner that implies sponsorship or endorsement by AWS";
  - "In most cases, AWS does not provide licenses or other authorization for use of AWS content in third party publications".
- **Our reading.** Drawing a customer's architecture diagram in our app, and letting them export it, is "use … to create architecture diagrams", which is the use the grant names. Shipping the icon files as a resale asset (an icon library or a download) is not covered and we don't do it.
- **Rules we follow:**
  - icons unmodified, with no recolouring, cropping or stretching;
  - only the icons we draw are bundled, under `apps/web/public/aws-icons/2026-07-31/`: 36 SVG files on 31 Dec 2026 (33 icons, three of them in light and dark variants), each listed with its SHA-256 in that folder's `MANIFEST.json`;
  - `AWS-Cloud_32.svg` is used for the AWS Cloud group, never `AWS-Cloud-logo_32.svg` (it contains the AWS logo mark);
  - no AWS logo anywhere else;
  - every diagram and export carries "AWS Architecture Icons © Amazon Web Services. Cloudoptics is not affiliated with or endorsed by AWS."
- **Legal check.** Q6 asks the founder to have counsel confirm the reading before launch. It costs nothing to ask AWS through the partner contact.
- **Updates.** A quarterly update is a deliberate PR that bumps the folder date. The icon map (`kind` to file) is tested against the folder.

### AWS conventions

Colours are read from the official group SVGs in the package, with dashed/filled styles from the diagrams.net AWS 4 library (see below).

| Group | Icon file | Colour | Style |
|---|---|---|---|
| AWS Cloud | `AWS-Cloud_32.svg` | `#242F3E` (diagrams.net `#232F3E`) | Solid outline, no fill |
| Region | `Region_32.svg` | `#00A4A6` | Dashed outline |
| VPC | `Virtual-private-cloud-VPC_32.svg` | `#8C4FFF` | Solid outline |
| Availability Zone | *(no icon in the package)* | `#147EBA` | Dashed outline, label only |
| Public subnet | `Public-subnet_32.svg` | `#7AA116`, fill `#F2F6E8` | Filled |
| Private subnet | `Private-subnet_32.svg` | `#00A4A6`, fill `#E6F6F7` | Filled |
| Auto Scaling group | `Auto-Scaling-group_32.svg` | `#ED7100` | Dashed |
| AWS Account | `AWS-Account_32.svg` | `#E7157B` | Solid |

**Sizes.** Service icons ship at 16/32/48/64 px and resource icons at 48 px. Group icons are 32 px. We draw service and resource nodes at 48 px and group icons at 32 px in the top-left corner of the box. These are the package's own sizes; the icons page links no separate sizing guide. Q7 asks whether to buy into the PowerPoint toolkit's guidance slides.

**Layout.**

```
AWS Cloud
  > Region
      > VPC
          > AZ
              > public/private subnet
                  > resources
```

Regional services (S3, DynamoDB, SQS, SNS, Lambda without visible VPC placement, API Gateway) sit in a "Region services" band inside the Region, outside the VPC. Global services (CloudFront, Route 53) sit inside AWS Cloud, outside the Regions. "Users / Internet" sits outside AWS Cloud. Shared resources have a dashed outline.

**Cost overlay.**

- Every node shows its cost badge, e.g. "$212/mo".
- Every group box shows its total.
- The title bar shows the application total, the shared allocation and "not tied to a resource".
- Optional heat colouring of badges, colour-blind safe and never recolouring the icons.

### Rendering approach

| Library | Licence (npm, checked 15 Dec 2026) | Use |
|---|---|---|
| `elkjs` 0.12.2 | **EPL-2.0 OR GPL-3.0-or-later** | Chosen layout engine. Its layered algorithm with hierarchical handling lays out nested compound nodes and routes edges across group borders. It runs in a Web Worker. Under EPL-2.0 we may bundle it unmodified; any change to ELK's own files would have to be published. We don't change them, and it goes in the third-party notices. |
| `@dagrejs/dagre` 3.1.5 | MIT | Not chosen. We found no documented option for laying out several levels of nested groups in one run, which ELK documents. It is kept only as a fallback idea. |
| `@xyflow/react` 13.1.0 | MIT | Not chosen for v1. A plain React SVG renderer is enough, keeps exports pixel-identical to the screen, and avoids a canvas/DOM mix. Pan and zoom come from a small transform wrapper. |
| `html-to-image` 1.11.13 | MIT | Not needed: we export our own SVG directly. |

- **Pipeline.** The API returns `(snapshot graph, groups, costs)`. The web worker runs ELK (`elk.hierarchyHandling = INCLUDE_CHILDREN`, `elk.algorithm = layered`, orthogonal edge routing, fixed 48 px node size plus label) and returns positions. A React `<svg>` draws groups, icons (`<image href>` to the bundled SVGs), edges by provenance style, and badges.
- **Layout cache.** The layout is deterministic for a given input and ELK version. It is stored with the snapshot (`map_layout`), so the report and exports reuse it, and customer drag adjustments are kept.
- **Exports (AC4):**

  | Format | How |
  |---|---|
  | SVG | Serialise the rendered `<svg>` with the icon SVGs inlined |
  | PNG | Draw that SVG onto a canvas at 2× |
  | draw.io (`.drawio`) | Uncompressed `mxfile` / `mxGraphModel` XML using the **diagrams.net AWS 4 shape library** styles, so it opens editable with native shapes |

- **draw.io styles,** taken from `Sidebar-AWS4.js` in jgraph/drawio (Apache-2.0):

  | Shape | Style |
  |---|---|
  | AWS Cloud | `shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_aws_cloud_alt;strokeColor=#232F3E;fillColor=none;verticalAlign=top;align=left;spacingLeft=30;fontColor=#232F3E;dashed=0;` |
  | Region | `…grIcon=mxgraph.aws4.group_region;strokeColor=#00A4A6;…;dashed=1;` |
  | AZ | `fillColor=none;strokeColor=#147EBA;dashed=1;verticalAlign=top;fontColor=#147EBA;` |
  | VPC | `…grIcon=mxgraph.aws4.group_vpc2;strokeColor=#8C4FFF;…` |
  | Private subnet | `…grIcon=mxgraph.aws4.group_security_group;grStroke=0;strokeColor=#00A4A6;fillColor=#E6F6F7;…` |
  | Public subnet | Same, with `strokeColor=#7AA116;fillColor=#F2F6E8;fontColor=#248814` |
  | Resources | `shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.<name>` (e.g. `ec2`, `lambda`, `rds`, `elasticache`, `dynamodb`, `cloudfront`, `fargate`); the exact `<name>` for each kind is pinned by a fixture test |

  Cost badges are separate text cells, so the customer can delete them.

## 8. Data model and migrations

Migrations 0053 and up; numbers are taken at merge. Every table has `tenant_id`, `ENABLE` + `FORCE ROW LEVEL SECURITY`, a `tenant_isolation` policy `USING/WITH CHECK (tenant_id = app_current_tenant())`, and `scheduler_read` only where a sweep needs it. Every table is in the deletion code's `TABLES` and in the cross-tenant and data-version guard lists, as in ADR-015/022.

```sql
map_snapshot (id uuid pk, tenant_id, connection_id, started_at, finished_at,
  status text check (status in ('running','succeeded','partial','failed')),
  regions text[], coverage jsonb,          -- per service: ok | denied | throttled | not_called
  collector_version text, unique (tenant_id, id))

map_node (tenant_id, snapshot_id, node_id text, kind text, arn text, native_id text,
  account_id char(12), region text, az text, vpc_id text, subnet_id text,
  parent_group text, name text, tags jsonb, cfn_stack text, attrs jsonb,
  primary key (snapshot_id, node_id))

map_edge (tenant_id, snapshot_id, src text, dst text, kind text,
  provenance text check (provenance in ('config','derived','inferred','customer','bill')),
  evidence text not null, confidence text, primary key (snapshot_id, src, dst, kind))

map_group (id uuid pk, tenant_id, connection_id, name text, signal text  -- awsApplication|stack|tag|component|manual
  , rules jsonb, status text check (status in ('suggested','confirmed','rejected')),
  confirmed_by uuid, confirmed_at, confirmed_without_edit bool, shared bool default false)

map_group_answer (group_id pk, tenant_id, live text, downtime text, sensitivity text,
  busiest text, busiest_tz text, answered_by uuid, answered_at)

map_membership (tenant_id, snapshot_id, group_id, node_id, share numeric(6,5) default 1,
  allocation_rule text, primary key (snapshot_id, group_id, node_id))

map_cost (tenant_id, snapshot_id, node_id text null, bucket text,  -- node | region_unattributed | no_resource | costed_not_discovered
  resource_id text, period_start date, period_end date, usage_type_group text, cost_usd numeric(18,6))

map_layout (tenant_id, snapshot_id, group_id, elk_version text, positions jsonb, adjusted jsonb)

map_report (id uuid pk, tenant_id, group_id, snapshot_id, catalogue_version text,
  price_list jsonb,          -- {service: {version, publicationDate, effectiveDate}}
  metrics_window tstzrange, answers jsonb, facts_hash bytea,
  plan jsonb, narrative jsonb, narrative_source text check (narrative_source in ('llm','template')),
  model_id text, created_at, created_by uuid)
```

`resource` and `cost_resource_daily` are unchanged. The map reads them and does not write to them.

**Retention.** The last 3 snapshots per connection, plus any snapshot a report points to, are kept.

## 9. Jobs, API and screens

### Jobs (Procrastinate, queue `costmap`)

- `costmap.discover(tenant, connection)`: assumes the map role; runs the collectors per Region (four Regions at a time; EC2 `MaxResults`; adaptive retry); writes the snapshot; then defers the next job.
- `costmap.build(snapshot)`: graph derivation, grouping suggestions, membership by confirmed rules, cost join, and layout invalidation.
- **Schedule.** `costmap.poll` runs daily at `23 3 * * *` for connections with `map_access = 'on'`. It is daily rather than every 12 h because architecture changes slowly and calls are throttled.
- **On demand.** "Refresh map" uses `defer_once` keyed per connection, like `inventory.scan`.
- `costmap.report(group)`: on demand, plus monthly after the bill closes.

### API

| Route | Access |
|---|---|
| `GET /v1/tenants/{t}/map/applications` | List, with cost and status |
| `GET …/map/applications/{g}` | Graph, groups, costs, layout, coverage |
| `POST …/map/applications/{g}/confirm`, `PATCH` (rename, rules, split overrides), `POST …/reject` | Members and admins |
| `PUT …/map/applications/{g}/answers` | Members and admins |
| `GET …/map/applications/{g}/moves` | Viewers and up |
| `POST …/map/applications/{g}/reports`, `GET …/reports/{r}` | Report create (members and admins) and read (viewers and up) |
| `GET …/map/applications/{g}/export?format=drawio` | draw.io export (server-built XML). SVG and PNG are made client-side. |
| `POST …/map/refresh`, `GET …/map/coverage` | "What we couldn't see" |

All routes go through `require_role` and are added to the route-table tests. None of them are reachable with a connect-invite session.

### Screens

1. **Map onboarding.** What the role reads and never reads, plus the CloudFormation step.
2. **Applications list.** Suggested and confirmed groups, cost per application, "Not in an application", shared groups.
3. **Confirm group.** Members with the reason each was included ("tag app=shop", "stack shop-prod", "connected via ALB"), edit and merge, confirm.
4. **Four questions.**
5. **Application diagram.** Cost overlay, provenance legend, shared badges, exports, "What we couldn't see" panel.
6. **Moves.** Card per move: saving, pillar table, assumptions, confidence, steps/IaC, rollback, sources.
7. **Architecture report.** In-app page with a print layout; the browser saves it as PDF, as the monthly reports do.

All screens use the design tokens, meet WCAG 2.2 AA, and give every diagram a text alternative (an accessible table of nodes, edges and costs).

## 10. Architecture report: current vs optimised

Every confirmed application gets a report. It analyses the current architecture, proposes an optimised one that costs less (or costs more where AC6 requires resilience), and justifies every change. It is a **deterministic pipeline**:

```
facts → catalogue → planner → narrative
```

No retrieval-augmented generation decides anything. Only the last step uses a language model, and it only writes prose.

### 10.1 Facts layer

The facts are frozen into the report's evidence pack, and every fact has an id such as `F-node-…`, `F-cost-…`, `F-metric-…`, `F-price-…` or `F-answer-…`.

- **Graph.** The discovery snapshot (`snapshot_id`).
- **Cost.** Cost per resource for the last 30 days from `map_cost` (CUR 2.0 / FOCUS).
- **Utilisation.** CloudWatch `GetMetricData` through `CloudopticsResourceReader`, for the last 14 days at 1-hour periods. Retention: 1-minute data for 15 days, 5-minute for 63 days, 1-hour for 455 days.

  | Namespace | Metrics (statistic) |
  |---|---|
  | `AWS/EC2` | `CPUUtilization` (Avg/Max), `NetworkIn`/`NetworkOut` (Sum). Memory needs the CloudWatch agent (`CWAgent`, `mem_used_percent`) and is used only if present. |
  | `AWS/EBS` | `VolumeReadOps`/`VolumeWriteOps` (Sum), `VolumeIdleTime` (Sum) |
  | `AWS/ApplicationELB` | `RequestCount` (Sum, by `LoadBalancer` and `TargetGroup`), `ConsumedLCUs`, `ActiveConnectionCount` (Sum), `HealthyHostCount` (Avg/Min) |
  | NAT gateway (`AWS/NATGateway`, T6) | `BytesOutToDestination`, `BytesInFromSource`, `BytesOutToSource`, `BytesInFromDestination` (Sum), `ActiveConnectionCount` (Max) |
  | `AWS/RDS` | `CPUUtilization`, `DatabaseConnections`, `FreeableMemory`, `ReadIOPS`, `WriteIOPS` (Avg) |
  | `AWS/ElastiCache` | `CPUUtilization` (≤ 2 vCPU) or `EngineCPUUtilization` (≥ 4 vCPU), `CurrConnections` |
  | `AWS/Lambda` | `Invocations` (Sum), `Duration` (Avg/p95), `ConcurrentExecutions` (Max) |
  | `AWS/ECS` | `CPUUtilization`, `MemoryUtilization` (by `ClusterName` and `ServiceName`) |
  | `AWS/DynamoDB` | `ConsumedReadCapacityUnits`/`ConsumedWriteCapacityUnits` (Sum) |
  | `AWS/S3` | `BucketSizeBytes`, `NumberOfObjects` (daily, at no extra cost) |
  | `AWS/CloudFront` | `Requests`, `BytesDownloaded` (us-east-1 only, `Region=Global`) |

  - **Limits.** Up to 500 queries and 100,800 data points per call. 500 requests/s per Region (adjustable).
  - **Cost to the customer.** "$0.01 per 1,000 metrics requested". GetMetricData is always charged. A 60-resource application with about 4 metrics each costs about $0.0024 per report. The onboarding dialog says so.
- **Prices.** The AWS Price List Query API (`pricing:GetProducts`, `DescribeServices`, `GetAttributeValues`), called from **our** account through `api.pricing.us-east-1.amazonaws.com`, with filters on `regionCode` plus `instanceType`/`productFamily`/`volumeApiName`. Filter values are confirmed with `GetAttributeValues` (T7).
  - Each product carries `version` and `publicationDate`, and each term has an `effectiveDate`. The report stores all three as its **price date**.
  - Limits: 10-token bucket refilling at 5/s; ≤ 100 results per page. Prices are cached in the existing `price_catalog` by `(service, region, sku, version)`.
  - AWS notes the Price List is "for informational purposes only. If there's a difference … AWS charges the prices on the service pricing page", so the report says so.
- **The four answers.**

### 10.2 Catalogue

The move catalogue of §6 is versioned YAML. Its well-formedness is tested in CI:

- every `wa_bp` id is in `wa_ids.yaml`, which was checked against the framework pages;
- every source URL is in the Sources section of this ADR or its successors;
- every formula only references declared facts;
- `conflicts_with` is symmetric.

Sources are retrieved **deterministically by move id**, from the curated `sources` list on the move. Semantic retrieval is deferred to the later AI assistant.

### 10.3 Planner

The planner is pure Python with no I/O: `plan(facts, catalogue) -> Plan`.

1. Evaluate every move's `detect` against the facts and keep the matches with their bound evidence ids.
2. Drop moves whose `requires` are not met, e.g. any move with Reliability < 0 when `downtime ∈ {minutes, hours}` and `live = live`. Moves that are not `safe_without_answers` are dropped while answers are missing.
3. Resolve conflicts by a fixed order: resilience moves (M11, M12) first, then removal (M6, M10), then consolidation (M7, M9), then schedule (M8), then type changes (M2–M5), then network (M1). A later move is re-evaluated on the graph the earlier moves produced. For example, M8 changes M3's hours, so M3's saving is computed after M8.
4. Apply each kept move as a graph transform (add, remove or change nodes and edges) to build the **target graph**.
5. Recompute cost per node:
   - **unchanged nodes** keep their billed cost;
   - **changed nodes** use the move's formula with Price List prices;
   - **added nodes** use list prices times the assumed hours.
6. Produce **after-cost**, **before/after totals**, and a **diff** (`added`, `removed`, `changed` with old and new attributes) that drives the second diagram's highlights: green outline for added, red strike-through ghost for removed, amber for changed.

Same facts and same catalogue version give the same plan, byte for byte (`facts_hash`). A property test checks this.

### 10.4 Narrative

> **Decision (16 Dec 2026, founder, F1).** The optional AI naming step of §4 is not built: customer resource names, tags and stack names are never sent to an outside model to name or merge groups. Names come from rules and from people. Whether the report narrative below sends names (with or without redaction) stays open as Q7 and is decided in S6.

- **What the model sees.** Claude (a pinned model id, recorded as `model_id`) writes the summary and the "why" paragraph of each recommendation **only** from a JSON evidence pack: facts plus plan, each item with an id. The instruction requires every claim to cite `[F-…]` or `[P-…]` ids.
- **Validator.**
  1. Extract every number (currency, %, counts, sizes), every resource name or id, and every cited id from the text.
  2. Each one must appear in the pack, with numbers formatted the same way.
  3. Every cited id must exist.
  4. No move ids that are not in the plan.

  On any mismatch the section falls back to **template text** filled from the same pack. `narrative_source` records `llm` or `template` per section. Prices, savings and pillar scores are never written by the model; they are rendered from the plan.
- **Privacy.**
  - Resource names, tags and ids in the pack go to the LLM provider (Anthropic, US).
  - Workspace setting "Redact names sent to AI" (**on by default** for workspaces whose answer for any application is "personal" or "payment or health") replaces names and ids with stable aliases (`ec2-1`, `db-1`) before sending and maps them back after validation.
  - The provider is added to the **sub-processor list** (PRD v2 §5, release-checklist row 5) before the report ships.
  - A workspace can turn the narrative off entirely and get template text.
- **As built (S5b plan Task 26, 23 Dec 2026; Q7 = A, X2; corrected in #187 review fix round 1 to say exactly what the code does).**
  - Claude never sees a real name, whatever the setting. The pack carries numbered labels ("database 2"), and the model names a part only as a `[[label]]` marker.
  - When the workspace admin allows real names (`narrative_real_names`), markers in **validated** text are replaced by the real names afterwards. Otherwise they read as labels.
  - The validator (`report/validate.py`) replaces the four steps above. Section by section it checks: the section is the summary or a `why:<P-id>` of the pack; the text isn't empty or over 6,000 characters; no banned word; and no leak (an ARN, `aws:` id, workload id, AWS resource id, email address, web address with or without a scheme, "dot com", or any real name or id the job passes in, case-insensitive, three characters or more). Then sentence by sentence:
    - **Markers and ids.** Every `[[label]]` is a label of the pack; every `[F-…]`/`[P-…]` is a fact or item of the pack; every option, variant, move and veto id written out is in the plan. A `why:` section cites its own item.
    - **Attribution.** A sentence that names parts may cite, and quote, only facts and items about those parts (`copy.label_of`: `P-<slug>-…`, `F-cost-<slug>`, `F-profile-<slug>-…`, `F-breakeven-<slug>-…`). A fact about the whole application (`F-gate-eps`, `F-couldnt-…`) goes in a sentence that names no part.
    - **Numbers, an allow-list.** The strings of the facts and items the sentence may cite are taken out, whole and on a boundary (no letter, digit, decimal part, "×" or "≈" after, nor a magnitude in any case ("k", "M", "Bn", "tn", "t", "thou", "bil", "mill", "kilo", with or without a currency code such as "kUSD") after any spacing and common punctuation ("(k)", ", k", "— k") and even across a citation, ending on a word boundary so "to" or "then" after a figure still pass; "$412.50 k" is no quote; no letter, digit, sign, currency symbol, "×" or "≈" before). A range, payback or effort is quotable only as its formatted text, so no P10, P50 or P90 can move. Then nothing numeric may be left: no character Unicode counts as numeric (any script's digits, fractions, circled and Roman numeral characters, superscripts), no per cent or per mille sign, no capital Roman numeral of two letters or more, and no number word. The list in `validate.NUMBER_WORDS` is the authority; it includes zero to nineteen, the tens, hundred to trillion, dozen, score, couple, pair, fortnight, grand, brace, mil, half, quarter, double, triple, quadruple, twice, thrice, any "-fold", ordinals first to billionth, "per cent" and "percent", with plurals.
    - **AWS names with a digit.** These pass as whole words, in AWS's own case, because the digit is part of a product or architecture name and can't be read as an amount: `EC2` and `S3` (service names), `x86` and `arm64` (processor architectures; `x86_64` is an option variant id, checked as one), `IPv4` and `IPv6` (protocol versions), `Graviton2`, `Graviton3`, `Graviton4` (processor generations), and `v2` only right after "Serverless" (Aurora Serverless v2). A near miss ("EC3", "S4", "Graviton5", "EC2s", "v2" alone) is still a number. Item titles (catalogue names such as "Amazon EC2 On-Demand") are names, not numbers, and come out first.
    - **"one" and "first".** Both are common in prose but can't be told from quantities by a pattern. Decision: "one" passes only in "one-off"; "first" never passes. Text that needs them gets template text.
    - **Plain characters.** Tabs, no-break and narrow no-break spaces read as spaces and the non-breaking hyphen as a hyphen, before any check. What is left then holds only printable ASCII, common typographic punctuation, "×", "≈" and Latin-1 letters ("é"), so a lookalike letter from another script can't hide a number word. With digits they carry no figure: a digit beside one is still a digit, and a quoted string touching one is no quote. Latin-1 letters do let a number word of another language through (Limits). Other symbols, emoji and other scripts are still refused.
    - **Being checked.** A sentence that cites an item still being checked by Cloudboosta, or names a part with one, holds no number at all, whatever it cites.
  - Template text (`report/copy.py`) passes the same checks. It never puts a number in a sentence that names a part ("We recommend moving [[web service 1]] to … [P-…]. This could save … [P-…].").
  - **Limits.** The validator checks which strings a sentence quotes, not what it says about them. The right figure under the wrong verb passes: a part's cost called a saving ("[[web service 1]] could save $412.50 a month [F-cost-web-service-1]"); a test pins this. A sentence that names no part (no `[[label]]` marker) may cite any fact. So a figure can still be pointed at a part, including one with an item being checked, without its marker: by a pronoun ("It could save …"), by the part's option or product name ("Moving to Amazon Aurora Serverless v2 could save …"), or by a common noun ("The database could save …"). The validator can't tell which part such a sentence is about. Number words of other languages pass: with Latin-1 letters allowed, "zéro", "três" or "fünf"; and ASCII ones such as "dos" or "drei" were never caught. The system prompt tells the model to write in English and never to write a number in words, in any language. The system prompt also tells the model never to attach a number to a part with an item being checked, however it refers to it, and to quote a part's figures only from that part's facts; the validator can't enforce either. Every figure on the page still comes from the pack.
  - Problems are fixed codes, logged without the text.
  - One request per report, at the end of the report job, outside its time box:
    - `client.beta.messages.create` with the pinned `narrative_model` (default `claude-opus-5-5`), `output_config.format` (a JSON schema of the pack's sections) and effort `medium`;
    - server-side fallback `fallbacks: "default"`, with no tools, thinking setting or temperature;
    - `max_retries=0` and a 60 s timeout.
  - A refusal, the token limit, an error, a timeout or a section that fails validation gives template text. Each section falls back alone. `model_id` is the model that served.
  - **Off by default, twice.** The platform switch (`CLOUDOPTICS_NARRATIVE_ENABLED`, owner action O11) is off: the code default is false (`platform/settings.py` `narrative_enabled`), and since #246 (31 Dec 2026) Staging setup and Production setup carry it from each environment's GitHub variable (`NARRATIVE_ENABLED`; `PRODUCTION_NARRATIVE_ENABLED` for production), so a variable never set leaves the setting off the app and the code default (off) applies (docs/11g RB-18). The workspace switch is opt-in: `tenant.narrative_enabled` defaults to false, and migration 0072 sets it to false for every existing workspace (decision of the #187 review; the founder can revisit it at O11). `tenant` is FORCE ROW LEVEL SECURITY and the schema owner on the managed cluster has neither superuser nor BYPASSRLS, so 0072 lifts FORCE for its UPDATE and restores it in the same transaction (the 0024 pattern). A test runs 0072 as such an owner. Only a workspace admin can turn it, or `narrative_real_names`, on (`PATCH /v1/tenants/{t}`, audited as `tenant.updated` with before and after).
  - **Model (founder, O11).** The default stays `claude-opus-5-5`. Anthropic's pricing page (read 23 Dec 2026) also lists Claude Opus 5.6 and Claude Sonnet 5.6 at the same prices as Opus 5.5 and Sonnet 5.5, and suggests starting with Opus 5.6. Which model to pin is the founder's choice at O11; `narrative_model` changes it without code. Sources: Anthropic, below.

### 10.5 Reproducibility

`map_report` stores:

- `snapshot_id`;
- `catalogue_version`;
- the Price List `version`/`publicationDate`/`effectiveDate` per service;
- the metrics window;
- the answers;
- `facts_hash`;
- `model_id`;
- and the validated narrative.

Re-rendering a report never calls AWS or the model again.

### 10.6 Report sections

1. **Summary.** Current vs optimised monthly cost (viewer's currency), net change, moves that cost more and why, a one-line risk statement, and the confidence mix.
2. **Current diagram** (§7).
3. **Optimised diagram** with the diff highlighted.
4. **One block per recommendation:**
   - evidence (cited facts);
   - the change;
   - the **saving calculation shown** (formula, inputs and prices with their date);
   - a six-pillar table with reasons;
   - Well-Architected ids;
   - assumptions;
   - confidence;
   - rollback;
   - steps and IaC;
   - sources.
5. **What we couldn't see** (§11).
6. **Appendix:** inventory, prices with date and Price List version, method (pipeline, catalogue version, model id, validator result), and the advisory notice.

Outputs are the in-app page and a PDF from the print layout.

## 11. "What we couldn't see" (AC7)

Built from `map_snapshot.coverage` and the cost join, on every map and report:

| Item | How to let us see more |
|---|---|
| Services denied or not called (with counts from Resource Explorer) | Turn on the map role |
| Lambda VPC placement | Q2 |
| CloudFront origins and API Gateway integrations | Q2 |
| SNS subscribers | Not offered (personal data) |
| Actual traffic between resources and the NAT byte split | VPC Flow Logs; not requested in v2 |
| Costed resources not discovered (with cost) | Usually a Region or service not scanned |
| Container cost per service | Split cost allocation data (guided opt-in) |
| Member accounts without the role | Existing rollout messages |
| Data transfer not tied to a resource | None; shown as a total |

## 12. Test plan

- **Recorded fixtures** under `apps/api/tests/fixtures/aws_map/`. These are JSON responses that copy the **documented response shapes** of each call: `NetworkInterface` with `interfaceType`, `TargetHealthDescriptions`, `Service.loadBalancers`/`networkConfiguration`, `ListBuckets` with `BucketRegion`, CUR rows with the NAT ARN form.
- **Fixture accounts.** Three synthetic accounts:
  1. classic 3-tier, 2 AZs, ALB, ASG, RDS Multi-AZ, NAT per AZ;
  2. serverless: API Gateway, Lambda, DynamoDB, SQS with a DLQ, S3;
  3. messy startup: untagged, one NAT for 3 AZs, gp2, single-AZ prod RDS, two ALBs, a dev env running 24/7.

  Fakes are generated with botocore's `Stubber`, so request parameters are validated against the botocore service models. Unlike a hand-written fake, they check that we call real operations with real parameter names.
- **Unit tests.** Collectors, graph derivation (public/private/isolated), grouping order and shared detection, cost join (ARN, native id, S3 prefix, blank id, costed-not-discovered), the reconciliation identity, each move's detect and saving against hand-computed expectations, planner determinism and conflict order, the narrative validator (number mismatch → template; unknown id → template; redaction round-trip), and draw.io XML (schema and style strings).
- **Security tests.**
  - The CFN policy guards (§2).
  - A collector allow-list: the code may only call operations in `docs/aws-map-permissions.md`, enforced by a botocore event hook in tests that fails on any other call.
  - Cross-tenant RLS tests for every new table.
  - The route-table test.
- **Web tests.** Vitest for the renderer (icon map complete, groups nested, badges) and a snapshot of the ELK input. Playwright export smoke tests (SVG, PNG, `.drawio` downloaded).
- **Real-account test list** (staging account and two design partners), to run before each stage merges:

  | Test | What it checks |
  |---|---|
  | T1 | Update page parameter flow |
  | T2 | API Gateway list resource paths |
  | T3 | Nested stack roll-up fields |
  | T4 | `line_item_resource_id` forms for ELB, EBS, RDS, Lambda, DynamoDB, CloudFront |
  | T5 | Lambda arm64 vs x86 usage types |
  | T6 | NAT CloudWatch namespace |
  | T7 | Price List filter values for NAT and gp2/gp3 |
  | T8 | Resource Explorer `ListResources` with no customer index or view |
  | T9 | Data transfer resource ids, present or blank |
  | T10 | EC2 MaxResults 1000 for DescribeInstances and 500 for DescribeVolumes accepted (no InvalidParameterValue) |
  | T11 | Update the `cloudoptics-access` stack in place to 2.2.0 with `IncludeSplitCostAllocationData=true`: the update completes without replacing `CurExport` (same export ARN) and `GetExport` shows `INCLUDE_SPLIT_COST_ALLOCATION_DATA = TRUE`; back to `false` works too. Only then is `CLOUDOPTICS_COSTMAP_SPLIT_OFFER` turned on. |
  | T12 | With split data on (ECS on EC2, a NAT gateway with the optional policy): the `line_item_resource_id` form of ECS task split rows and Fargate task lines; that `aws:ecs:serviceName` reaches `resource_tags`; the NAT allocated-row resource id at `eni` granularity. |
  | T13 | M9: for one ALB over a week, the hourly `Sum` of CloudWatch `ConsumedLCUs` against the bill's `LCUUsage` hours for the same hours. The docs don't settle that they are equal (the move reads them so; `ReservedLCUs`, its sibling, is documented that way: "the one-hour total for ReservedLCUs is 6,000, and the one-minute total is 100"). A wrong reading only hides load balancers: were the per-minute points rates, the hourly `Sum` would be 60 times the LCU-hours and fewer ALBs would read as low, never a busy one as low. |
  | T14 | A regional NAT gateway in a real VPC: `DescribeNatGateways` returns `AvailabilityMode` `regional`, `AutoProvisionZones` and no `SubnetId`, and the private subnets' routes name its id (A2 reads it so from the API reference). |

## 13. Stages (PR-sized)

| Stage | Scope | Acceptance criteria |
|---|---|---|
| **S1 Role and discovery** | Template 2.1.0 (`EnableApplicationMap`, `MapRole`, StackSet parameter), callback and Check access, opt-in screen, collectors, `map_snapshot`/`map_node` raw storage, coverage, daily job | **AC1:** role off by default; policy matches §2; CI guards pass; deny list in place; billing-only connections unaffected. **AC8:** collector allow-list test; no write calls. T1, T2, T8, T10 done. |
| **S2 Graph and grouping** | Edges with provenance, subnet types, group signals 1–5, shared detection, confirm/edit/reject, four questions (AI naming dropped, F1) | **AC2:** groups from awsApplication, stacks, tags and network; customer confirms every group; `confirmed_without_edit` recorded. **AC3:** four questions stored and editable. T3 done. |
| **S3 Cost join** | `map_cost`, allocation rules, reconciliation, applications list with cost in the viewer's currency | **AC4** (cost part): cost per application in the viewer's currency; reconciliation within 1%; costed-not-discovered listed. T4, T9 done. |
| **S4 Diagram** | Icons bundled, ELK worker, SVG renderer, cost overlay, PNG/SVG/draw.io export, "What we couldn't see" panel, accessible table | **AC4** (diagram): AWS group conventions, costs on the diagram, PNG and draw.io export open correctly in diagrams.net. **AC7:** couldn't-see on every map. Exit gate of 5a measured from here. |
| **S5 Moves** | Catalogue v1 (M1–M12), CloudWatch facts, Price List facts, move cards | **AC5:** only catalogue moves; each with saving, six pillars, assumptions, confidence, steps/IaC. **AC6:** M11/M12 shown for live apps lacking resilience. **AC8:** advisory only, no apply button. T5, T6, T7 done. |
| **S6 Architecture report** | Planner and target graph, before/after diff diagram, evidence pack, Claude narrative with validator and template fallback, redaction setting, sub-processor entry, report storage, print/PDF | Every number in a report traces to the pack; the validator fallback is tested; same inputs give the same plan; the report stores snapshot, catalogue version, price date and model id; the PDF prints with both diagrams. **AC5–AC8** hold in the report. |

## Consequences

- Customers can grant the map without broadening the inventory role, and can see in CloudTrail exactly what it reads. The cost of that is one more role, and a template bump that every customer must apply by updating the stack.
- Leaving out calls that can return secrets leaves real gaps: Lambda placement, CloudFront origins, API Gateway integrations and SNS subscribers. They are listed rather than guessed.
- Every edge carries provenance, so the diagram never shows a guess as fact, and the planner relies only on `config`/`derived` edges.
- The report is reproducible and auditable. The model writes prose only, and the numbers come from code.
- New sub-processor (the LLM provider) and a redaction setting.
- We depend on AWS's quarterly icon releases and on the reading of the icon terms (Q6).
- EPL-2.0 code (elkjs) enters the web bundle unmodified, and goes into the third-party notices.

## Alternatives rejected

- **AWS Config as the source:** customer cost, off by default.
- **Resource Explorer as the source:** no relationships, 1,000-result cap.
- **`ViewOnlyAccess`:** reads secrets, and changes under us.
- **Extra statements on the resource role:** see §2.
- **Flow-log analysis:** PRD out of scope.
- **dagre or React Flow:** §7.
- **An LLM-chosen or RAG-chosen architecture:** PRD §9 rules out AI-written whole architectures; the planner is deterministic.

## Decisions at acceptance (15 Dec 2026)

- **Q2: no.** `lambda:ListFunctions`, `cloudfront:ListDistributions` and the other calls in §1 "Not called" stay excluded and are in the deny list.
- **Q1: keep for now.** The resource role stays in the single stack as in 2.0.x; only the map role is opt-in. Revisit before launch.
- **Q3–Q7** are decided in the stage that needs them (S3 for Q3 and Q5, S6 for Q4 and Q7, before launch for Q6).
- **Amendments for S1:**
  - the connection carries `map_access` (`off`, `requested`, `on`, `lost`) and `map_checked_at`, instead of a `capabilities.map` flag;
  - `map_snapshot` gains `node_count`;
  - S1 stores raw configuration nodes (`route_table`, `security_group`, `eni`, `listener`, `listener_rule`, `event_source_mapping`, subnet groups, `cfn_stack`, `aws_application`, `elastic_ip`, `eigw`, `vpc_peering`, `tgw_attachment`, plus `vpc`, `az`, `subnet`) that S2 turns into edges and groups.
  - S1 Task 4: attrs extended with non-sensitive configuration fields needed by S5b (listed in §1), 15 Dec 2026. Task 5: RDS instance keeps its cluster identifier (instance -> cluster link).
- Implementation plan for S1: `docs/superpowers/plans/2026-12-15-costmap-s1-aws.md`.

## Decisions for stage 2 (16 Dec 2026)

- **F1: no AI naming** (§4, §10.4). No naming module, flag or naming migration.
- **F2: the 5a exit gate** = confirmed without edit / (confirmed + rejected suggestions); merges count as edits; undecided suggestions excluded (§4).
- **Amendments made while building S2** (plan `costmap-s2-sdd`, PR A #145 and PR B):
  - `map_group` carries `seed_key`, `suggested_name`, `signal` (adds `shared` and `manual`), `edited`, `rejected_by/at`, `merged_into`, `baseline` and `version` (optimistic concurrency); `map_membership` carries `role` (`member`, `shared_use`), `reason`, `also_matches` and `confidence` (`low` = only a security group admitting itself: shown as "possible", left out of any cost split); `share` and `allocation_rule` stay NULL until S3. New `map_setting` (per-workspace tag keys).
  - `map_node.subnet_type` (NULL = couldn't check) and `map_snapshot.graph_version`/`built_at` plus build attempts; tag-only Lambda and CloudFront nodes; the synthetic `asg` kind; `member_of` edges to clusters in signal 4; a subnet whose only non-local routes go to gateway endpoints is isolated; inferred links use the engine's default port; `awsApplication` matches the application ARN or its `applicationTag` value.
  - Shared groups are stored confirmed by the system (`confirmed_by` NULL), are read-only and have no questions. Manual groups are confirmed when made, are never "without edit", and stay applied if unconfirmed.
  - A decided component group whose seed resource is deleted is re-seeded to a live member of its component by the build (its identity and version are kept). The same holds for a component merged into a decided group (an `any_of` entry): the build picks the live component its last members overlap most.
  - **Why reseeding does not bump `GRAPH_VERSION`.** The carry-forward rule ("any grouping-rule change bumps `GRAPH_VERSION`") exists so that snapshots built under old rules are rebuilt. Reseeding changes only which seed is *stored* for a group. Every regroup computes all memberships afresh from the stored rules, the snapshot's nodes and edges, and the groups' last members. No membership stored under `g1` depends on the old seed in a way a rebuild would change: the PR A reseed finds the same component, and merged groups (`any_of`) first exist in PR B, so no stored result predates `reseed_merged`. A bump would only rebuild every snapshot to produce the same rows.
  - One writer per connection: routes, builds, regroups and the settings job take a transaction-scoped advisory lock on the connection before any snapshot or group row lock. A write works on the newest good snapshot. If that snapshot's build failed, it works on the newest built one instead (`build.regroup_target`, which decisions and settings both use).
  - A settings change queues one regroup job per connection after commit. Migration 0055 (not the dropped AI-naming migration) adds `map_snapshot.regrouped_at` and a `scheduler_read` policy on `map_setting`. With them, the hourly sweep also re-queues any connection whose settings are newer than its visible map's last regroup, so a lost enqueue is caught within the hour.
  - Answers carry `answeredAt` as a precondition (409 if someone saved since).
  - `baseline` is the set of members at the customer's last decision; "new since you confirmed" is members minus baseline, cleared by "Mark as seen" (`acknowledge`), which is not an edit.
  - Routes: `POST /map/applications` (manual group), `POST …/{g}/restore` (rejected or confirmed back to suggested), `POST …/{g}/merge`, `GET/PUT /map/settings`; the list reports the build state (`ready`, `pending`, `stale`, `none`).

## Decisions for stage 3 (16 Dec 2026)

- **Q3 (16 Dec 2026, founder): split shared costs by default** by the §4 rules; customer override per resource; rule shown on hover; rules versioned (`a1`). Low-confidence uses are left out. The part of a NAT gateway we can't tie to an application stays in its Shared group.
  - Rules `a1` (`costmap/allocation.py`): `own`, `alb_requests` (CloudWatch `RequestCount` per target group; `even_fallback` with the reason when it can't be read or is zero), `nat_enis` (running network interfaces in the subnets routed to the NAT gateway; always labelled an estimate), `aws_split` (traffic from AWS split cost data when present, hours by the estimate; before the first split day, by the estimate), `even` (every other shared kind, including NLB), `custom` (an override applies only while its applications equal the current users; otherwise it is reported as out of date), `excluded_low_confidence`, `unallocated` (the Shared group's remainder). Shares are rounded to 5 decimal places by largest remainder so each resource's shares sum to exactly 1.
  - Network interfaces keep `Status` from stage 3 (`COLLECTOR_VERSION` `s3.0`); maps collected earlier count every interface and say "older map; counted all".
- **Q5 (16 Dec 2026, founder): offer split cost allocation data in S3** as a guided opt-in. These are the customer's own steps:
  1. tick Split cost allocation data (ECS, EKS, Networking flexible cost allocation) in Cost Management preferences, in the management or standalone account (console only, no API, 24 h);
  2. update the `cloudoptics-access` stack with `IncludeSplitCostAllocationData=true` (template 2.2.0);
  3. optionally, attach an FCA policy to each NAT gateway (VPC console, CLI or `AWS::EC2::FcaPolicy`), because without it NAT traffic is not split by AWS.

  Cloudoptics never changes the preference, the export or the policy. When split data is off, container cost per service shows 'could not split' and NAT uses the ENI estimate. AWS prepares data from the current month onward; earlier days keep our rule.
  - Template 2.2.0 changes only the export (the `!If [SplitData, ...]` query with the four `split_line_item_*` columns and `INCLUDE_SPLIT_COST_ALLOCATION_DATA`); no IAM statement changes. For a stack on 2.1.0 the update is shown as optional, only needed for AWS split cost data (containers and NAT gateway traffic).
  - Cloudoptics reads the export definition with the existing billing role (`bcm-data-exports:GetExport`, `costmap/split_data.py`) once a day from the cost job and on demand; the offer sits behind the server flag `costmap_split_offer`, off until owner test T11 passes on a real account.

### Stage 3 amendments (cost map S3 PR A #148 and PR B, 16 Dec 2026)

- **Data model (§8).** `map_cost` gains `source` (`bill` | `aws_split`), `first_split_day`, `detail` (charge category, EKS namespace, or `ecs_service_unknown`), `service_code`, `account_id` and `region`, and a `bucket` (`node`, `region_unattributed`, `no_resource`, `costed_not_discovered`). New tables: `map_metric_sum` (ALB request counts per period, so a re-cost makes no call), `map_split_override` (a customer's split, versioned) and `cost_split_daily` (AWS split lines, owned by ingestion; kept out of `cost_daily` and `cost_resource_daily`, so no total changes). `map_snapshot` gains `cost_version`, `costed_at`, `cost_period`, `cost_total_usd`, `cost_reconciled` and `cost_stats`; `map_membership` gains `allocation_note`; `cloud_connection` gains `split_export` and `split_checked_at`. Every table follows the RLS rules of §8.
- **Shares.** Every resource's shares sum to exactly 1, with the Shared group holding the part no application takes (unresolved network interfaces, requests to target groups outside an application, or a resource nobody uses). Low-confidence uses get share 0 and `excluded_low_confidence`; the screen calls them "possible" and shows no money for them.
- **Join rule for ECS tasks (§5).** An ECS task ARN lands on the service named by the ECS-managed tag `aws:ecs:serviceName` in its cluster, else the cluster's only service; otherwise it is listed as "Fargate tasks in cluster {cluster} (service unknown)" under costed but not discovered. Tag keys match without case or punctuation (CUR 2.0 `resource_tags` keys). T12 records the real forms.
- **EKS.** Pods are not map nodes. EKS pod split lines land on the cluster node, with the namespace in `detail` for a per-namespace breakdown (the S4 diagram reads it; the S3 screen shows the cluster's total).
- **Period (plan A1).** `through` = the newest `usage_date` in `cost_daily` minus one day (that day is still filling); `start` = `through` minus 29 days, clamped to the first day with data; the label is "Last N complete days (dates)". This is not the Overview's month to date, and the screens say so next to the figures. When the newest bill day is more than 3 days old, the screens say "No new bill data since {day}. These figures may be out of date." The hourly sweep re-costs when newer bills arrive.
- **FX (plan A2).** One rate per period and connection: each day's `fx.quote` weighted by that day's spend (`costs.period_rate`, the `fx.convert_days` rule), `estimated` when any day's rate is. Every part converts at the same rate, so the parts still add up in local currency. If a day with spend has no usable rate, the route returns `fx = null` with `fxMissing`, and the screens show USD with "No {currency} rate for some days; amounts in USD". The note reads "Billed in USD; converted at about {rate} per $ (average of daily rates)".
- **NAT gateways across accounts.** AWS lets only the account that owns a NAT gateway attach a cost allocation policy. When other accounts send traffic through it (a shared VPC), the AWS split lines name network interfaces the map may not tie to an application; that part, and any traffic before the first split day, is spread by our network-interface estimate (`aws_split` note "hours by estimate"), and the screen says so.
- **Split override API (plan A9).** `PUT /map/splits/{connection_id}/{node_id}` (`node_id` is a path parameter because ARN node ids hold slashes) with `{version, mode: "rule" | "custom", shares}`. The application-costs lines carry `users` (the applications a custom split must name, with today's shares) and `overrideVersion`. The editor works in percent with 2 places and sends 5-place shares adding to 1.00000. Versioning (review of #149, migration 0058): `map_split_override.version` is an optimistic-concurrency counter that never restarts. `mode: "rule"` does not delete the row; it sets the row's `mode` to `rule`, clears the shares and adds 1 to the version, and the cost computation ignores rows in mode `rule`. A custom split after a reset continues from that version, so a save made against any earlier version is a 409. The line's `overrideVersion` is the row's version (0 when the resource was never split), and the editor offers "Use the default rule" only while the line's rule is `custom`.
- **Template 2.2.0.** Parameter `IncludeSplitCostAllocationData` (default `false`) switches only the stack's own CUR 2.0 export (`INCLUDE_SPLIT_COST_ALLOCATION_DATA` and the four `split_line_item_*` columns). No IAM change. The 2.1.0 to 2.2.0 update is offered as optional (`updateOptional`, `updateNote`) only while `costmap_split_offer` is on; customers on 2.1.0 lose nothing.
- **Founder O1 = (b) (16 Dec 2026).** Besides the console steps and the documented CLI commands, an optional template `infra/cloudformation/nat-cost-allocation.yaml` (1.0.0) adds one `AWS::EC2::FcaPolicy` (`NetworkResourceType: natgw`, `ReportingGranularity: [eni]`, `Dimensions: [data-transfer, data-processing]`, `ShowBackEnabled: true`) and one `AWS::EC2::FcaPolicyAssociation` (`FcaPolicyId: !GetAtt …FcaPolicyId`, because `Ref` returns the ARN; `NetworkResourceId` = the NAT gateway). It holds no IAM resource, is separate from the access stack, is served with the other templates, and is never applied by Cloudoptics. Without it, NAT costs use our estimate, marked.

## Decisions for stage 4 (16 Dec 2026)

- **S4-F1: the ELK layout engine is accepted.** Its worker (467 KB compressed) is a separate download, fetched only on the diagram page and cached; the rest of the app keeps the 300 KB budget. Built in PR B.
- **S4-F2: the exit gate counts every workspace except Cloudoptics' own and test workspaces.** The exclusion is one setting, `map_gate_excluded_workspaces` (env `CLOUDOPTICS_MAP_GATE_EXCLUDED_WORKSPACES`, workspace ids, kept by staff). The score is shown to Cloudoptics staff only, as counts, with no workspace named: `GET /v1/admin/analytics/map-gate` (staff with MFA), reading `map_group` across workspaces through a SELECT-only `analytics_read` policy (migration 0059) that only the staff dependency enables. The plan's first design (workspaces created by staff accounts) was not buildable: `tenant` records no creator, and row-level security hides `tenant`, `membership` and `app_user` across workspaces, so an explicit list replaces it without reading anyone's email across workspaces.
- **S4-F3: AWS icons on during the beta,** with the attribution line. The server flag `costmap_aws_icons` (env `CLOUDOPTICS_COSTMAP_AWS_ICONS`, default `true`) switches every AWS icon to a neutral glyph on screen and in every export if counsel says no. **Q6 stays open as a launch blocker.**

### Stage 4 amendments (cost map S4 PR A)

- **Diagram model (§7).** `costmap/diagram.py` (`DIAGRAM_VERSION = "d2"`) places each drawn resource in one box: Internet; AWS Cloud > AWS account (only when the application spans several) > Region > Region services | VPC > Availability Zone > subnet > Auto Scaling group; Global services (CloudFront, Route 53) inside AWS Cloud. Resources spanning AZs (load balancers, ECS services, RDS clusters, ElastiCache without an AZ) sit at VPC level with "spans N Availability Zones"; an RDS Multi-AZ instance sits in its AZ with its standby named. EBS volumes and Elastic IPs are drawn where what they are attached to is drawn; an EKS node group with its cluster. A volume whose instance another application holds goes in its Availability Zone in that instance's VPC; a resource with no Region sits in a "Region unknown" box (`d2`). An Auto Scaling group is a box only when its drawn instances share one parent, otherwise a badge. Edges collapse through target groups and route tables with the weakest provenance on the chain.
- **Route (§9).** `GET /map/applications/{g}/diagram` draws the newest built snapshot (as the review screen) and attaches costs only when that snapshot is the newest costed one (ambiguity A1); a possible use shows no money.
- **Diagram money (PR #150 review).** `totalUsd` is the costs route's `costUsd` and each drawn resource's `allocatedUsd` is its costs-route line, so the diagram and the review panel never disagree. `notDrawnUsd` is computed from what is left out (the not-drawn members' lines, plus one sum for members past the 2000 cap), never as total minus drawn, so it is 0 when nothing is left out and never a phantom amount. `roundingUsd` = total − drawn − not drawn is shown separately: at most half a micro-dollar per rounding (the total, each line, each line's usage-type groups). Largest-remainder distribution was considered and not used, because it would change per-resource amounts away from the costs route's lines.
- **Not tied (A5, coordinator decision 16 Dec 2026).** On the diagram, `notTiedUsd` is data transfer not tied to a resource only (`region_unattributed`), which is non-negative in normal bills. Credits, tax, support and other charges with no resource are listed in `notTiedBreakdown` with the costs route's `NOT_TIED` categories, so nothing is hidden and nothing is netted into one figure. Neither is added to the application's total.
- **"What we couldn't see" (§11).** One builder, `costmap/couldnt_see.py`, for the review screen and every diagram; every line has a stable `key`, amounts travel in `costUsd` (shown in the viewer's currency, never inside the text), and "Actual traffic between resources" is always present. Fixed lines appear only for kinds the application has.

### Stage 4 amendments (cost map S4 PR B, the diagram page)

- **§7 Rendering approach.**
  - Layout: ELK 0.12.2 (`layered`, `INCLUDE_CHILDREN`, orthogonal edges, left to right, `randomSeed` 1, so the same input always gives the same drawing). The worker is the unmodified `elkjs/lib/elk-worker.min.js`, emitted by Vite as its own hashed asset (`?url`), fetched only by the diagram page and stopped when the page closes. Above 300 resources, after 20 s, or on any layout error the page shows the table and says why.
  - Deviation from the plan: above 300 resources the message is "This application has {n} resources, too many to draw well. Use the table." The plan's "or export the table as CSV" is dropped, because no CSV export of the table is built in this stage.
  - Budgets (`scripts/check-bundle-size.mjs`): the app stays at 300 KB gzipped without the worker; the worker has its own 480 KB budget (467.1 KB today) and must be byte-identical to the package file and absent from `index.html`.
  - Exports are built in the browser, **including draw.io**, so §9's `GET …/export?format=drawio` is not built (A2). `map_layout` is deferred until drag adjustments or the S6 report need it (A2).
  - SVG: the screen drawing rendered off-screen in export mode, serialised with `XMLSerializer`; icons inlined as `data:` URIs fetched from our own origin; no script, event attribute, link or external URL; no ids, ARNs or account ids in the file.
  - PNG: the SVG drawn at 2× on white (at most 16,777,216 pixels and 32,767 px a side), with the draw.io file in a `tEXt` chunk `mxfile` before the first `IDAT`, saved as `<name>.drawio.png`, so diagrams.net opens it as an editable diagram.
  - draw.io: an uncompressed `mxfile` built with DOM methods; boxes are container cells with geometry relative to their parent; costs are separate text cells (deletable); links are parented to the box ELK routed them in, with relative bends; ids are `b/n/c/t/e<index>`; `html=1` labels are HTML-escaped. Styles are the diagrams.net AWS 4 library strings verbatim, pinned in `apps/web/src/diagram/__fixtures__/drawio-aws4-styles.json` and compared by a test. CI validates the generated files against `mxfile-1.0.xsd` (SHA-256 pinned) with xmlschema 4.3.2.
  - Every export carries a header: name, period, total and shared part, the not-drawn and rounding parts when they carry money, the currency and rate basis (CUR AC4), "Drawn from configuration on {date}. Advisory only.", the export date, the key in words and, in aws mode, the attribution.
- **§7 AWS conventions.**
  - Labels and totals are in ink. AWS group colours are only on outlines and group icons, because several fail text contrast on white (measured for the bundled set). Resource icons are the package's `_Light` variants on light and `_Dark` on dark; all bundled icons were measured at 3:1 or more against their card.
  - Dark theme deviations: the AWS Cloud outline uses the control-border token, subnet fills are transparent, and `_Dark` icons are used. Exports are always light, whatever the viewer's theme.
  - Account boxes only for multi-account applications; the Auto Scaling group box only when its drawn instances share a parent (otherwise a badge); multi-AZ resources at VPC level with "spans N Availability Zones" (PR A model).
  - Isolated subnets use the private subnet style; a subnet of unknown type, and the Internet, Region services and Global services boxes, use a neutral dashed outline (in draw.io, the library's dashed "Generic group").
  - On screen and in the SVG and PNG (aws mode), the Internet box draws its resource icon (`Res_Internet_48`) at the package's 48 px, centred, with its name under it; other boxes draw their 32 px group icon in the top-left corner.
  - The draw.io export copies the diagrams.net library styles, so its Account (`#CD2264`) and Auto Scaling group (`#D86613`) colours differ from the package (`#E7157B`, `#ED7100`) used on screen, SVG and PNG (A9). The library's Availability Zone and generic group get `container=1`; nothing else changes.
  - The screen reads the app's tokens (`tokens.css`); a test checks every token the drawing uses exists in light and dark.
- **§7 Cost overlay.** One share-out per diagram and currency view (USD and local separately): resources, not drawn and rounding are shared out to whole minor units of the total, so the displayed parts add up to the displayed total. Box totals and the shared figure are sums of displayed badges. A "possible" use shows the word and no money. "Data transfer not tied to a resource" is connection-level context, shown beside the total and never added (A5). Heat colouring is not built (A8). Meaning is never by colour alone: link provenance is a dash pattern, shared resources have a dashed outline and the word "shared", and the key says so in words.
- **§9.** Route `GET /map/applications/{g}/diagram` (PR A); page `/applications/{g}/diagram` (`?view=table` for the table), linked from the review screen and the applications list; staff route `GET /v1/admin/analytics/map-gate` (migration 0059, PR A).
- **§11.** The builder `costmap/couldnt_see.py` with stable line keys; one panel (`CouldntSeePanel`) on the review screen and on every diagram.
- **§12.**
  - Unit tests: layout determinism and fallbacks, the share-out (hand cases and a seeded property test), the table as a full equivalent, keyboard (one tab stop, roving focus, Enter/Escape), exports (structure, escaping, no requests other than same-origin icons, library styles), PNG chunks and CRC.
  - Demo-build E2E (`apps/e2e/playwright.demo.config.ts`, Chromium and WebKit): axe at 1280 and 390 px in light and dark with the computed colours checked, keyboard through every resource, no sideways scroll at 390 px, the three downloads, and icons and worker under `/demo/`.
  - Owner test **T13**: open the `.drawio` and `.drawio.png` exports in diagrams.net (web and desktop) and check native AWS shapes, nested groups, deletable costs, edges and the header; open the SVG in a browser; repeat once with `costmap_aws_icons` off.
- **Accessibility found by the E2E.** Resource buttons hold no visible text: the wrapped label and the cost are drawn beside the button and hidden from assistive technology, and the button's name starts with the full label (WCAG 2.5.3 Label in Name).

## Decisions for S5b (17 Dec 2026; amendments proposed 20 Dec 2026)

ADR-024 stage S5b (deployment-model recommendations) moved into the January 2027 client pilot (PRD v2 stage 3d, founder, 17 Dec 2026). It is now built before this ADR's S5 and S6, so it changes parts of them. The S5b implementation plan proposes the changes; ADR-024 "Amendments (proposed, 20 Dec 2026)" records them in full. Only Q7 below is a decision already taken. Everything else is **PROPOSED** until the founder accepts the ADR-024 amendment set.

**Checked against main, 31 Dec 2026:** every piece marked PROPOSED below is built, and is now marked BUILT with where it is. In ADR-024, X3 was accepted on 20 Dec 2026 (FQ9 = a); X2, X4 and X12 are still proposed there, so the founder can still change what was built for them.

- **Q7 = A (17 Dec 2026, founder).** The report wording is written by Claude exactly as §10.4 designs it. Claude writes only the summary and the "why" paragraphs, from the evidence pack only. The deterministic planner decides, chooses, ranks and prices everything. The validator (with ADR-024 A9) rejects any section whose numbers, ids or names differ from the pack, and that section gets template text. The model id is stored per report. The conditions of the decision:
  - only the evidence pack is sent: no snapshot, tags or bill lines;
  - names are redacted by default;
  - the validator and the template fallback are tested with altered-number cases;
  - Anthropic is on the sub-processor list and in the privacy notice before the first pilot report.

  F1 still holds: nothing sends names to a model to name or merge groups. Q7 is therefore decided in S5b, not S6 as "Decisions at acceptance" said.
- **§10.4 redaction default — BUILT (ADR-024 X2, still proposed there; follows Q7 = A).** "Redact names sent to AI" becomes the workspace setting `narrative_real_names`, off by default for **every** workspace, not only those with a sensitive answer. Names and ids become generic labels ("web service", "database 1"). They are mapped back after validation only when an admin turns real names on; otherwise the screen shows a legend that we render. "A workspace can turn the narrative off" becomes the setting `narrative_enabled`. Planned default on; as built the default is **off** (migration 0071 added `tenant.narrative_enabled`, default true, and `tenant.narrative_real_names`, default false; 0072 set `narrative_enabled`'s default and every existing row to false; §10.4 "Off by default, twice"). §10.5's `model_id` is the model that served the request. Whether a server-side refusal fallback may serve it is the founder's question FQ10, **pending**; the code already asks for it (`fallbacks: "default"` in `costmap/report/narrative.py`, §10.4 "As built"), and nothing is sent while the platform switch is off (O11).
- **Sub-processor timing.** S6's acceptance criteria list the sub-processor entry. It now lands before the first pilot report with wording (S5b owner action O11), and until then every report uses template text.
- **Q4 (which plan includes the report narrative).** For the S5b report, ADR-024 Q17 already puts S5b in Starter, and PRD v2 §7 lists the application cost map and deployment-model recommendations under Starter. Q4 stays open for the full S6 report only.
- **S5 and S6 pieces built early — BUILT (ADR-024 X4, still proposed there).**
  - From S5: the move-catalogue schema and loader, and `wa_ids.yaml` (§6, §10.2), **without** the M1–M12 entries, which stay in S5 with their CloudWatch and Price List facts and move cards. Built: `costmap/moves/schema.py`, `catalogue.py`, `wa_ids.yaml`. Since then the S5 work built M1–M8 and M10–M12 with their move cards, behind the `costmap_moves` setting (off); see "Amendments for S5 moves (25 Dec 2026)".
  - From S6: the planner (§10.3), with the §10.3 conflict order as a fixed list that stays empty until S5; `map_report` (§8, §10.5) with ADR-024 A4's columns; the evidence pack, validator, Claude narrative and template fallback (§10.4); and the report page with a print layout and §10.6 sections 1 (summary), 4a–4c (ADR-024 A10), 5 (what we couldn't see) and 6 (appendix). Built: the conflict order is `CONFLICT_ORDER` in `costmap/deploy/plan.py`, the full §10.3 list since it was added (#184; never the empty list planned), which the S5 moves' planner (`costmap/arch/plan.py`) follows without M9; `map_report` (migration 0066); `costmap/report/` (`pack.py`, `validate.py`, `narrative.py`, `copy.py`); the report page (`apps/web/src/pages/applications/Report.tsx`, `report.print.css`).
- **Stays in S6.** The current and optimised diagrams in the report (§10.6 items 2 and 3), the target graph and diff, the PDF "with both diagrams", and ADR-024's "re-platform move drawn in the optimised diagram as a graph transform". Until then the report links to the S4 diagram page.
- **§10.1 prices — BUILT (ADR-024 X3, accepted 20 Dec 2026, FQ9 = a; X12, still proposed there).** "Price List from our account" needs the IAM Roles Anywhere broker role to gain three Price List reads and `ec2:DescribeSpotPriceHistory` (FQ9 = a, decided 20 Dec 2026). As built, the broker role gains two actions, `pricing:GetProducts` and `ec2:DescribeSpotPriceHistory` (`infra/aws/bootstrap.py` `PRICE_LIST_READS`): `DescribeServices` and `GetAttributeValues` are left out because nothing calls them. Prices are cached in new global tables `aws_price_rate` and `aws_spot_price` (migration 0064), which carry the Price List version and dates, not in the existing `price_catalog`.

## Amendments for S5 moves (25 Dec 2026)

5b-MOVES PR A builds §6's moves M1 to M8 and M10 to M12 and the move cards (S5), behind a
setting that stays off. The rest of §6, §9 and §10.3 holds; these are the changes and the
choices the ADR left open. M9 needs CloudWatch (`ConsumedLCUs`) and comes in PR A2.

- **Setting.** `CLOUDOPTICS_COSTMAP_MOVES` (default false) and `CLOUDOPTICS_COSTMAP_MOVES_WORKSPACES`
  (workspace ids). Off, or on for other workspaces, the route answers S5b's exact
  `404 {"detail": "Not available for this workspace."}`. S5b's own setting does not turn it on.
  Each environment turns it on by itself: the GitHub variable `COSTMAP_MOVES` = `true`
  (production `PRODUCTION_COSTMAP_MOVES`) and the secret `COSTMAP_MOVES_WORKSPACES` (production
  `PRODUCTION_COSTMAP_MOVES_WORKSPACES`), then that environment's setup run (docs/11g RB-18);
  never the DigitalOcean console.
- **Route.** `GET /v1/tenants/{t}/map/applications/{g}/architecture-moves`, viewers and up,
  through `require_role` and in the route-table test. §9 named it `…/moves`; ADR-024's
  deployment-model moves came first, so these are "architecture moves". It reads only: there is
  no apply or write route, and it builds no AWS client (AC8). Money comes in the reader's
  currency next to USD (`*_shown`), as on every S5b screen.
- **Moves that are also recommendation rules (controller decision, 25 Dec 2026).** M2 is R3
  (`R3_gp2_gp3`), M3 is R6 (`R6_graviton`), M6 is R10 (`R10_idle_nat`), M8 is R7
  (`R7_schedule_ec2`, `R7_schedule_rds`) and M10 is R2 (`R2_idle_lb`). There is no second
  detector or saving formula: the move is found when the application holds a resource with an
  open (new, assigned or in progress), primary recommendation of that rule, the saving is the
  recommendation's own (to the cent), and the card carries the recommendation id. A
  recommendation adds to the total once, whichever move links it. It is about the node by ARN
  when both have one, else by the id the inventory keeps (EC2, EBS and NAT gateway ids; an RDS
  instance's identifier, which is its name); a Name tag is never an id. R2 matches by ARN only:
  the inventory keeps a Classic Load Balancer by its name with no ARN, and an ALB may have the
  same name (#233 review I1). R2's idle means active with no healthy targets; Trusted Advisor's
  idle check covers Classic Load Balancers only and is not what R2 reads.
- **The application's own nodes.** Its memberships with a share above 0. A share of 0 is a
  "possible" use the allocation did not count (rule `excluded_low_confidence`): no move reads it
  as the application's (#233 review B1). So §6's detection and formulas for these five are the
  rules' (`analysis/`), not the table's: for example R10 finds an idle NAT gateway from zero
  billed `NatGateway-Bytes`, not from CloudWatch `BytesOutToDestination`, and R7 from the hourly
  CPU values, not from "95% of hours on the bill".
- **Moves with their own formula** (M1, M4, M5, M7, M11, M12) work from the costed snapshot, the
  answers and the Price List copy (`aws_price_rate`), never from CloudWatch:
  - M1: a range from 0 to the NAT `data_processing` cost this application carries (its
    membership share of each routed NAT), confidence low. Without the share or the bill it says
    "couldn't check".
  - M4: RDS (MySQL, PostgreSQL, MariaDB; not Aurora or clusters) and ElastiCache (per
    replication group, times its nodes). The cheapest Graviton class of the same size that is
    cheaper wins; a dearer one is no move (Redis `cache.r7g.large` costs more than
    `cache.r5.large` in eu-west-2). Memcached says "couldn't check", as the node count is not
    collected.
  - M5: the x86 GB-second cost × (1 − arm64 price / x86 price), first tier of each.
    The GB-seconds are the function's x86 bill lines summed per resource
    (`cost_resource_daily`, joined to the map by resource ID; it keeps no line type). A
    Savings Plan's SavingsPlanNegation line never reaches that sum: the CUR guide shows it
    with negative usage (-1.5 against 1 + 0.5 covered), grouped by Savings Plan, operation,
    usage type and zone, so with no resource ID (cur-sp.html, read 26 Dec 2026), and the
    per-resource sums keep only lines with a resource ID. A test pins it on AWS's shape. The
    CUR fixture wrote negations positive on the covered line's resource ID, which would have
    doubled the sum; since FIXTURE-SP it writes AWS's shape itself
    (`tools/cur-fixture/tests/test_negation_shape.py` guards it), and #227's mapping
    cur2-focus-2 gives a negation no usage either way.
  - M7: keep the busiest NAT; (n − 1) × NAT hourly × 730 − the removed NATs' bytes × the
    inter-AZ price × 2. The × 2 is an assumption the card states: the CUR guide charges
    `DataTransfer-Regional-Bytes` "for both inbound and outbound traffic"; a real bill (T7/T9)
    is to confirm the direction for NAT traffic.
  - M11: a NAT gateway for each of the application's zones that routes to a gateway in another
    zone and has no available one of its own: added that count × NAT hourly × 730. Where each
    such zone already has one, only the routes change: the card says so and carries no money.
    A NAT gateway whose zone isn't read (its own or its subnet's) says "couldn't check".
  - M7 and M11 count public NAT gateways only (`ConnectivityType`, public by default). A
    private one reaches other VPCs and on-premises networks, not the internet ("the internet
    gateway drops the traffic"), so it is neither folded into one by M7 nor a zone's own
    gateway for M11 (#233 verify P10).
  - M4 with no price for the x86 class in the Region says "couldn't check" with M12's
    reason ("AWS lists no price for this in the Region"), not nothing.
  - M12: added Multi-AZ − Single-AZ instance price × 730, plus the storage bill × (Multi-AZ
    storage price / Single-AZ − 1); storage other than gp2 or gp3 says "couldn't check".
  - The application's subnets include an ECS service's and an EKS managed node group's
    (`subnets`). A node group whose subnets weren't read or aren't in the snapshot makes M1, M7
    and M11 "couldn't check" for it, never silent.
  - An UNKNOWN detection names what wasn't read (MultiAZ, another application's answers, a NAT
    gateway's zone, node group subnets, a price being fetched), never "the bill lines".
  - The IaC shown is the move's templates for the card's subject: ElastiCache's for an
    ElastiCache M4, RDS's for RDS; M1 shows the S3 and DynamoDB gateway endpoints it adds.
- **Prices.** A request never calls AWS. A price not in our copy makes the card say "couldn't
  check" ("The price isn't in our copy of the AWS Price List yet; we're fetching it.") and,
  after the commit, queues `costmap.arch_prices` (queue `costmap`, one run at a time, at most
  40 references, the services EC2, RDS, ElastiCache, Data Transfer and Lambda). The job uses the
  broker's existing `pricing:GetProducts` with no transaction open, and records what AWS does
  not list for 7 days; a price AWS does not list is "no twin", not a question. A failed fetch is
  queued again after 15 minutes, an hour and four hours, then left; the waiting retry holds the
  payload's queueing lock, so page reads meanwhile queue nothing. While a cheaper Graviton
  class is still being fetched, M4 shows the saving it has and says the other may be cheaper
  still. Data Transfer
  rows have no `regionCode`, so that service is filtered by `fromRegionCode`; the inter-AZ
  price is `DataTransfer-Regional-Bytes` (the `xAZ-In`/`xAZ-Out` rows are listed at 0.00).
- **Gates, as built.** A move with Reliability < 0 is dropped for a live application with down
  time "minutes" or "hours"; a move with Cost < 0 (M11, M12) is dropped when the application
  answered it is not live, and asks for the answers while "live" is unanswered (unknown is not
  a no: a design choice listed for the founder); a move that is not `safe_without_answers` (M3,
  M4, M5, M7, M11, M12) asks for the missing answers instead of a saving. M7 also needs every
  application on those NAT gateways to tolerate it; the system "Shared" group is not an
  application (it never answers), and another application that hasn't answered makes M7
  "couldn't check" with its own reason (#233 review I2). Personal or payment/health data adds a Security note to the moves that change
  network paths (M1, M6, M7, M10, M11).
- **Order.** §10.3's order without M9: M11, M12, M6, M10, M7, M8, M2, M3, M4, M5, M1. A kept
  move changes the graph the later ones read (M7 removes NAT gateways and reroutes, M12 sets
  Multi-AZ, M8 scales the hours), and a later move that conflicts with a shown one on the same
  resource is not shown. Same inputs give the same bytes (`plan_bytes`, canonical JSON), with a
  property test over shuffled inputs.
- **Versions (#233 review I3).** The architecture moves have their own version,
  `arch_version` ("a" + 12 hex digits over `wa_ids.yaml`, `arch_wa_ids.yaml`,
  `arch_facts.yaml` and m1 to m12). S5b's `moves_version` and `options_version` are computed
  over exactly the inputs they had before (no architecture move, `options/facts.yaml` without
  `arch.*`), so they keep main's values and S5b's approvals, tied to them through
  `decision_key`, are never asked again because of this work. A test pins both values and
  checks that editing an architecture move, its facts or its WA ids changes only
  `arch_version`.
- **Cut lists.** Past 5,000 members (or network nodes) the moves cover the first 5,000 and the
  view's `notes` says so. Each total shown is the sum of the counted cards as shown, so the
  cards add up to it in every currency.
- **Real-account tests.** T5 and T7 are still to run on the staging account; T6 (NAT
  CloudWatch namespace) moves to PR A2 with M9.
- **Not in the catalogue.** Single-AZ for a database whose application is not live (removing a
  Multi-AZ standby) is covered by neither M8 nor M12. It is a candidate for a later catalogue
  move. M1 adds a free *gateway* endpoint; it is not the 4c rule R15, which removes idle
  *interface* endpoints.

## Amendments for S5 moves A2 (1 Jan 2027)

5b-MOVES PR A2 builds M9 and reads regional NAT gateways, behind the same `CLOUDOPTICS_COSTMAP_MOVES`
setting (still off). The route's `deferred` list is now empty and the order is §10.3's whole list:
M11, M12, M6, M10, M7, M9, M8, M2, M3, M4, M5, M1.

- **M9, as built.** The application's serving ALBs in one account, Region, VPC, scheme (an
  internal and an internet-facing one never merge) and IP address type (`IpAddressType`, kept by
  the collector: a dualstack ALB merged into an ipv4 one would drop its IPv6 clients; ALBs of a
  map built before the type was kept are grouped apart and the card says "couldn't check:
  rebuild the map to check this", review n-r1-9), two or more, after M10
  removed the idle ones. The move is found when each is *low*, the merged one fits the ALB
  quotas, every application on those ALBs tolerates it (as M7: not live, or down a day or
  longer; the system "Shared" group is not an application), and the saving outlasts the rule
  evaluations the merge can add (below). Kept: the busiest, named on the card. Saving: (n − 1) ×
  the ALB hour (Price List `AWSELB` `LoadBalancerUsage`, `options/alb.yaml`'s reference) × 730,
  confidence medium.
- **Capacity units after the merge (PR #279 review S1).** Each hour is charged on its busiest
  dimension ("You are charged only on the dimension with the highest usage"), so for new
  connections, active connections and bytes the merged ALB's capacity units are at most the
  sum of theirs. Rule evaluations are not: "Rule evaluations = Request rate * (Number of rules
  processed - 10 free rules)", 1,000 a second to an LCU, and "If you have 10 or fewer rules
  configured, the rule evaluations dimension is ignored" (the default rule is not counted, per
  the `RuleEvaluations` metric). Only a listener that two or more ALBs share grows (a listener
  moved to a port the kept one lacks keeps its rules and its requests). So: with at most 10
  non-default rules on every shared listener, nothing is added and the saving is exact (the card
  says no *shared* listener passes 10, review n-r1-2). With more, the most it can add is the
  ALBs' requests at their busiest hours (below) together, a second, times (the largest shared
  listener's rules − 10), as if every rule were processed for every request (the pricing page's
  own simplification), ÷ 1,000 capacity units an hour, × 730 × the Price List's LCU-hour
  (`LCUUsage`). That is taken off the low end (the high end stays the hours saved); when it
  reaches the hours saved the move is not proposed (`arch.alb_merge_saves` false); when it
  leaves less than a cent the card says "up to" the hours saved, never "0.00 to" (`lowUsd` null,
  review n-r1-5); and when a request series is not read the card says "couldn't check" with why
  and is not counted. A step asks for the kept ALB's own host at the lowest priority
  number ("Rules are evaluated in priority order, from the lowest value to the highest value.
  The default rule is evaluated last.").
- **Requests: every one counted at least once (review n-r1-1, the ALB CloudWatch metrics page
  read 1 Jan 2027).** `RequestCount` "is only incremented for requests where the load balancer
  node was able to choose a target", and is "Reported if there are registered targets". A
  request the load balancer answers itself is in another metric: `HTTP_Fixed_Response_Count`
  ("fixed-response actions that were successful"), `HTTP_Redirect_Count` ("redirect actions that
  were successful") or an answer code that originates from the load balancer
  (`HTTPCode_ELB_3XX_Count`, `_4XX_`, `_5XX_`: an authenticate action's sign-in redirect, a 503
  from a target group with no target). Each ALB's busiest hour of each of the six (`Sum`,
  one-hour periods, dimension `LoadBalancer`) is added up. A request in two of them (a redirect
  is in `HTTP_Redirect_Count` and `HTTPCode_ELB_3XX_Count`) counts twice, so the bound may be
  high, never low. The page: "If there are no requests flowing through the load balancer or no
  data for a metric, the metric is not reported", and the load balancer's five are reported when
  "There is a nonzero value". So an hour of a fresh series with no point had none: zero is the
  docs', not a guess. A series not stored fresh is never read as zero: "couldn't check". The
  review named the fixed-response and redirect counts; the three `HTTPCode_ELB_*` ones cover
  the requests neither counts.
- **Not compared, named on the card and in the steps (review S3).** The web ACL (AWS WAF: "You
  can associate each AWS resource with only one protection pack (web ACL)", so the moved hosts
  come under the kept one's, or none), mutual TLS (2 listeners in verify mode a load balancer,
  not adjustable), the load balancer attributes (idle timeout, client keep-alive, desync
  mitigation, invalid header handling, access logs, deletion protection), certificates (25 an
  ALB) and security groups. The Security pillar says what changes (score 0, as §6's table, once
  they are brought in line). The removed ALBs' public IPv4 charges are not counted.
- **Low.** The busiest hour over the last 14 days is at most 1 LCU (25 new connections a second,
  3,000 active connections a minute, 1 GB an hour for EC2, container or IP targets, or 1,000 rule
  evaluations a second: the LCU "measures the dimensions on which the Application Load Balancer
  processes your traffic (averaged over an hour)"). One busy ALB rules the move out. Fewer than
  7 days of points, or none read, is "couldn't check" with the reason, never "low".
- **Where the series come from.** The series the workload profile stores already
  (`profile/plan.py` `_alb`: `AWS/ApplicationELB` `ConsumedLCUs` and `RequestCount`, `Sum`,
  one-hour periods, dimension `LoadBalancer`, the same series keys), so an ALB the profile covers
  is never read twice; the load balancer's own five are read by the job only. The job makes the
  route's plan (`arch_routes.planned`) and reads only the series a card shown waits for (review
  n-r1-7): `ConsumedLCUs` of the ALBs whose card waits for it, and the six request metrics only
  of the ALBs of a group whose shared listener passes 10 rules, never of a group M10 dissolves.
  It reads those of the application's first 200 ALBs of its M9 groups by node id that don't
  reach within 2 days, 14 days of hours in one `GetMetricData` query each, through `cw_reader`
  with the resource role: each
  call is reserved against the connection's month read limit (`map_cw_budget`) and the
  workspace's daily metrics budget first, and priced from the rate card. It never creates or
  raises a limit: a new month carries the last accepted limit over, as the profile job does,
  and without one it reads nothing. A refused month pauses the month as the profile does; a
  refused day waits for 00:05 UTC the next day with the same try (a wait uses up no try, review
  n-r1-6). Any error but cancellation is a failed try (review n-r1-4: an AWS error, our broker's
  renewal still in progress, a database error, or the read running past 4 minutes, where it
  stops itself a minute inside the worker's 5-minute deadline): it is logged with its class and
  AWS's code only (`logs.error_summary`) and asked again after 15 minutes, an hour and four
  hours. After the last try fails, it is tried once more a day later. After that one fails too,
  the next round starts 7 days later. Each of these waits under the application's queueing lock,
  so views don't start the tries again meanwhile. A HEAD of the route queues nothing
  (`platform/head.py`, as for the prices) and says the same.
- **When it is queued, and what the card says (review S2, N6, N7).** The route queues the read
  after its commit only for ALBs a card shown still waits for (`ArchPlan.reads`, after the moves
  kept before: a group M10 dissolves asks for nothing), and only when no job of the application
  waits or runs (a running one is looked up too: Procrastinate's queueing lock "allows a single
  job in `todo` status" only). Each ALB without a series says why, from the connection's state,
  today's metrics against the daily budget (`aws_api_usage`) and the application's job
  (`procrastinate_jobs`, by its run and queueing locks; no migration): the CloudWatch charge not
  accepted; this month's limit reached; no resource role in its account; past the job's first
  200 ("not read"); being read now (a job running or due); today's budget used up, read after
  00:05 UTC tomorrow; the last read failed, tried again at about a time; every try so far
  failed (their count), tried once more at about a time (a day later); or every try failed
  (5 tries, the last on a day), tried again at about a time a week later. None of them promises
  minutes. The job says why it waits (its `wait` argument: the day's budget, a back-off, the
  held try or the week's rest), and the card is worked out from that, never from today's budget
  (review n-r1-3): a budget wait is never called a failure, after midnight or a raised budget
  too. During the week's rest a view starts the read at once only when the customer changed
  something the code already sees (review n-r1-6; no new signal): this month's accepted limit
  raised above the one the rest job recorded, or the stack's version other than the one it
  recorded. The route then drops the week's job (Procrastinate's `procrastinate_cancel_job_v1`,
  deleting a job still waiting) and queues the read after its commit. The charge's acceptance
  is no such signal: the read runs only after it, and it is set once.
- **Quotas.** From the inventory the map keeps (`listener`, `listener_rule`, `target_group`
  nodes): the merged ALB holds every ALB's non-default rules, plus one rule for each listener of
  a removed ALB on a port the kept one listens on already (its default action becomes a rule);
  a listener on another port stays a listener. At most 100 rules ("Rules per Application Load
  Balancer (excluding default rules)"), 100 target groups (not adjustable), 50 listeners and
  1,000 targets ("Targets per Application Load Balancer"; review N1), the targets counted per
  target group from `DescribeTargetHealth` as the collector keeps them. A Lambda function's
  target group has no VPC, so the route loads it by the ARN a listener's or rule's action names.
  When `DescribeListeners`, `DescribeRules` or `DescribeTargetGroups` was not read in the Region
  (the snapshot's coverage), or a target group's targets weren't, the quota check is unknown:
  the card says "couldn't check" and names it, never a pass. A quota over is a no whatever
  wasn't read.
- **No rule twin.** M9 has no analysis rule. `R2_idle_lb` is M10's, and M10 runs first: an ALB
  it removes is not counted again by M9, so the ALB's hours are never saved twice.
- **Regional NAT gateways.** The collector keeps `AvailabilityMode` (`zonal` or `regional`) and
  `AutoProvisionZones` ("For regional NAT gateways only: Indicates whether AWS automatically
  manages AZ coverage"). A regional one has no subnet. M7 folds zonal public NAT gateways only:
  a regional one is never counted or removed, and a NAT gateway whose mode can't be told (no
  mode and no subnet) makes M7 "couldn't check". M11 proposes nothing for subnets routed to a
  regional NAT gateway in automatic mode, which "associates EIPs in all AZs where your VPC has
  subnets"; in manual mode it says "couldn't check" (which zones it serves is not read). A
  regional one in automatic mode in the VPC serves the other zones, so M11 is then a route change
  with no money. A NAT gateway elsewhere in the VPC whose mode can't be told makes M11 "couldn't
  check" where it would add a gateway, as M7 (review N2): it may be a regional one serving them.
- **Private NAT gateways (#233 nit).** A subnet routed to a private NAT gateway has no way to
  the internet: M1, M7 and M11 no longer read it as the subnet's internet route.
- **Versions.** `arch_version` moves (m9.yaml, the new facts, COST06-BP04 in
  `arch_wa_ids.yaml`). S5b's `options_version` and `moves_version` keep main's values; a test
  edits m9.yaml and checks only `arch_version` changes.
- **Real-account tests.** T6 (NAT CloudWatch namespace) stays an owner test: M9 reads no NAT
  metric. T13 (`ConsumedLCUs` against the bill's LCU hours) and T14 (a regional NAT gateway's
  describe shape) are added. T13 stays the owner's (review N4): the metrics page says only "You
  pay for the number of LCUs that you use per hour" and "Statistics: All"; the reading follows
  `ReservedLCUs`, documented per minute with its hourly total as the hour's LCUs, and an error
  would only hide load balancers, never show a busy one.
- **Not built.** A regional NAT gateway in manual mode: the zones it serves (its addresses'
  `AvailabilityZone`) are not kept, so M11 says "couldn't check". The diagram draws no edge from
  a regional NAT gateway to the internet gateway (it has no subnet; AWS gives it its own route
  table). M9 does not suggest merging an ALB into one of another application. It compares no
  web ACL, mutual TLS mode, attribute, certificate or security group (named instead).

## Amendment: dates are UTC days (31 Dec 2026)

- A rate card's age (`options/rates.py`, Price List and Spot), the price date of a profile
  estimate (`profile_jobs.py`) and the 35 days of costed regions that discovery scans
  (`discovery.py`) count UTC days, as `cost_daily.usage_date` (the bill's UTC charge day) and
  the rate card's `today` do. PostgreSQL hands a `timestamptz` over in the session's
  `TimeZone`, so the code takes `.astimezone(UTC).date()`, and the window's first day comes
  from Python, not from `current_date`, which is the session's date. Tests read the values in
  zones from UTC-12 to UTC+14; the discovery test sets the session's zone and checks that the
  raw read came back in it.

## Open questions for the founder (as raised)

- **Q1.** PRD AC1 says billing-only stays the default, but `cloudoptics-access` already creates the resource role for everyone. Make the resource role optional too, or accept it as the default?
- **Q2.** Allow `lambda:ListFunctions` and `cloudfront:ListDistributions` and drop `Environment` / `CustomHeaders` in memory before anything is stored or logged? This gives better diagrams but goes against the "never call what can return a secret" line. The recommended default is no.
- **Q3.** Shared-cost default: the split rules in §4, or show shared costs unallocated?
- **Q4.** Which plan includes the report narrative? The PRD puts the map in Growth.
- **Q5.** Turn on split cost allocation data (ECS/EKS, networking) in the export? It changes the customer's Cost Management preferences and the export, so it is a separate opt-in.
- **Q6.** Counsel to confirm the icon-terms reading (SaaS display and customer exports) before launch.
- **Q7.** Pinned model and redaction default (on for everyone, or only for sensitive answers)?

## Sources

All accessed 15 Dec 2026.

**Discovery and permissions**
- AWS Resource Explorer pricing: https://aws.amazon.com/resourceexplorer/pricing/
- Resource Explorer quotas: https://docs.aws.amazon.com/resource-explorer/latest/userguide/quotas.html
- Resource Explorer setup, terms and concepts: https://docs.aws.amazon.com/resource-explorer/latest/userguide/getting-started-setting-up.html , https://docs.aws.amazon.com/resource-explorer/latest/userguide/getting-started-terms-and-concepts.html
- Resource Explorer supported resource types: https://docs.aws.amazon.com/resource-explorer/latest/userguide/supported-resource-types.html
- Resource Explorer API (ListResources, Search, Resource): https://docs.aws.amazon.com/resource-explorer/latest/apireference/API_ListResources.html , https://docs.aws.amazon.com/resource-explorer/latest/apireference/API_Search.html , https://docs.aws.amazon.com/resource-explorer/latest/apireference/API_Resource.html
- AWS Config pricing: https://aws.amazon.com/config/pricing/
- AWS Config recorder, getting started, advanced query, resource relationships: https://docs.aws.amazon.com/config/latest/developerguide/stop-start-recorder.html , https://docs.aws.amazon.com/config/latest/developerguide/getting-started.html , https://docs.aws.amazon.com/config/latest/developerguide/querying-AWS-resources.html , https://docs.aws.amazon.com/config/latest/developerguide/resource-config-reference.html
- SelectResourceConfig: https://docs.aws.amazon.com/config/latest/APIReference/API_SelectResourceConfig.html
- EC2 API throttling: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/throttling.html
- EC2 NetworkInterface: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NetworkInterface.html
- EC2 DescribeInstanceAttribute, ResponseLaunchTemplateData: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstanceAttribute.html , https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ResponseLaunchTemplateData.html
- VPC subnets (subnet types): https://docs.aws.amazon.com/vpc/latest/userguide/configure-subnets.html
- NAT gateway basics: https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-basics.html
- VPC Flow Logs: https://docs.aws.amazon.com/vpc/latest/userguide/flow-logs.html
- How Reachability Analyzer works: https://docs.aws.amazon.com/vpc/latest/reachability/how-reachability-analyzer-works.html
- Lambda ListFunctions, FunctionConfiguration, quotas: https://docs.aws.amazon.com/lambda/latest/api/API_ListFunctions.html , https://docs.aws.amazon.com/lambda/latest/api/API_FunctionConfiguration.html , https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
- ECS Service, ContainerDefinition: https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_Service.html , https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerDefinition.html
- CloudFront DistributionSummary, Origin: https://docs.aws.amazon.com/cloudfront/latest/APIReference/API_DistributionSummary.html , https://docs.aws.amazon.com/cloudfront/latest/APIReference/API_Origin.html
- S3 ListBuckets: https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListBuckets.html
- API Gateway GetApiKeys; Service Authorization Reference for API Gateway: https://docs.aws.amazon.com/apigateway/latest/api/API_GetApiKeys.html , https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonapigatewaymanagement.html
- Route 53 ListResourceRecordSets: https://docs.aws.amazon.com/Route53/latest/APIReference/API_ListResourceRecordSets.html
- Resource Groups Tagging API GetResources: https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html
- awsApplication tag; AppRegistry ListAssociatedResources: https://docs.aws.amazon.com/servicecatalog/latest/arguide/ar-user-tags.html , https://docs.aws.amazon.com/servicecatalog/latest/dg/API_app-registry_ListAssociatedResources.html
- CloudFormation resource tags (automatic `aws:cloudformation:*` tags): https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-resource-tags.html
- CloudFormation quick-create links; condition functions: https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/cfn-console-create-stacks-quick-create-links.html , https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/intrinsic-function-reference-conditions.html
- AWS managed policies ViewOnlyAccess, SecurityAudit, ReadOnlyAccess: https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ViewOnlyAccess.html , https://docs.aws.amazon.com/aws-managed-policy/latest/reference/SecurityAudit.html , https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ReadOnlyAccess.html

**Cost data**
- AWS Data Exports endpoint, us-east-1 only (read 31 Dec 2026; §1 "Region scope"): https://docs.aws.amazon.com/general/latest/gr/billing.html
- CUR 2.0 line item columns: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
- CUR 2.0 table: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html
- FOCUS 1.2 with AWS columns: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-focus-1-2-aws-columns.html
- Understanding data transfer charges: https://docs.aws.amazon.com/cur/latest/userguide/cur-data-transfers-charges.html
- Split cost allocation data; networking example: https://docs.aws.amazon.com/cur/latest/userguide/split-cost-allocation-data.html , https://docs.aws.amazon.com/cur/latest/userguide/example-split-cost-allocation-data-networking.html
- NAT gateway pricing: https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-pricing.html
- Amazon VPC pricing: https://aws.amazon.com/vpc/pricing/
- AWS PrivateLink pricing: https://aws.amazon.com/privatelink/pricing/
- EC2 On-Demand pricing: https://aws.amazon.com/ec2/pricing/on-demand/

**Moves**
- Gateway endpoints: https://docs.aws.amazon.com/vpc/latest/privatelink/gateway-endpoints.html
- AWS Graviton: https://aws.amazon.com/ec2/graviton/
- Lambda on Graviton2 (what's new, 29 Sep 2021): https://aws.amazon.com/about-aws/whats-new/2021/09/better-price-performance-aws-lambda-functions-aws-graviton2-processor/
- Lambda instruction set architectures: https://docs.aws.amazon.com/lambda/latest/dg/foundation-arch.html
- ElastiCache features: https://aws.amazon.com/elasticache/features/
- EBS General Purpose SSD volumes: https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html
- Trusted Advisor cost optimisation checks: https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html
- Instance Scheduler on AWS: https://docs.aws.amazon.com/solutions/latest/instance-scheduler-on-aws/solution-overview.html
- ALB quotas: https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html
- Elastic Load Balancing pricing: https://aws.amazon.com/elasticloadbalancing/pricing/
- RDS Multi-AZ; stopping a DB instance: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.html , https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html
- Well-Architected (six pillars): https://aws.amazon.com/architecture/well-architected/
- Well-Architected Framework release notes (16 Nov 2026 consolidation): https://docs.aws.amazon.com/wellarchitected/latest/framework/release-notes.html
- Well-Architected best practices used: https://docs.aws.amazon.com/wellarchitected/latest/framework/rel10-bp01.html , …/rel09.html , …/cost03-bp02.html , …/cost03-bp03.html , …/cost04.html , …/cost06-bp02.html , …/cost08-bp03.html , …/sec05-bp02.html , …/perf02-bp03.html , …/sus02.html , …/sus03-bp04.html (base https://docs.aws.amazon.com/wellarchitected/latest/framework/)

**Report facts**
- CloudWatch GetMetricData API; retrieving metric data (pricing); quotas: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html , https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-classic-getdata.html , https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_limits.html
- Service Authorization Reference, CloudWatch: https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazoncloudwatch.html
- Metrics pages: EC2 https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/viewing_metrics_with_cloudwatch.html ; CloudWatch agent https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-collected-by-CloudWatch-agent.html ; EBS https://docs.aws.amazon.com/ebs/latest/userguide/using_cloudwatch_ebs.html ; ALB https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html ; NAT https://docs.aws.amazon.com/vpc/latest/userguide/metrics-dimensions-nat-gateway.html ; RDS https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html ; ElastiCache https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/CacheMetrics.HostLevel.html ; Lambda https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-types.html ; ECS https://docs.aws.amazon.com/AmazonECS/latest/developerguide/available-metrics.html ; DynamoDB https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html ; S3 https://docs.aws.amazon.com/AmazonS3/latest/userguide/metrics-dimensions.html ; CloudFront https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/programming-cloudwatch-metrics.html
- AWS Price List: overview, Query API, reading price list files, billing quotas: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html , https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html , https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/reading-service-price-list-file-for-services.html , https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html
- GetProducts, ListPriceLists: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html , https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_ListPriceLists.html
- Service Authorization Reference, Price List: https://docs.aws.amazon.com/service-authorization/latest/reference/list_awspricelist.html

**Diagrams**
- AWS Architecture Icons (package, terms): https://aws.amazon.com/architecture/icons/
- AWS Trademark Guidelines (updated 5 Nov 2026): https://aws.amazon.com/trademark-guidelines/
- ELK `hierarchyHandling` option (INCLUDE_CHILDREN "will lay out that node and all of its descendants … in a single layout run"): https://eclipse.dev/elk/reference/options/org-eclipse-elk-hierarchyHandling.html
- diagrams.net AWS 4 library (shape styles), Apache-2.0: https://github.com/jgraph/drawio/blob/dev/src/main/webapp/js/diagramly/sidebar/Sidebar-AWS4.js
- npm registry metadata (licences): https://registry.npmjs.org/elkjs , https://registry.npmjs.org/@dagrejs/dagre , https://registry.npmjs.org/@xyflow/react , https://registry.npmjs.org/html-to-image

**Stage 3: cost join, split cost allocation data, NAT gateway policy (all read 16 Dec 2026)**
- Enabling split cost allocation data (console path; management or standalone account only; up to 24 hours; current month onward): https://docs.aws.amazon.com/cur/latest/userguide/enabling-split-cost-allocation-data.html
- Understanding split cost allocation data (the shared line keeps its cost; extra lines show the split): https://docs.aws.amazon.com/cur/latest/userguide/split-cost-allocation-data.html
- Examples (ECS/EKS; networking, where adding allocated rows to the unblended total "counts that cost twice"): https://docs.aws.amazon.com/cur/latest/userguide/example-split-cost-allocation-data.html , https://docs.aws.amazon.com/cur/latest/userguide/example-split-cost-allocation-data-networking.html
- CUR 2.0 split line item and line item columns: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-split-line-item.html , https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
- CUR 2.0 table configurations (`INCLUDE_SPLIT_COST_ALLOCATION_DATA`): https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html
- Data Exports query ("Table configurations can't be changed after an export is created") and editing export details (you can update table configurations): https://docs.aws.amazon.com/cur/latest/userguide/dataexports-data-query.html , https://docs.aws.amazon.com/cur/latest/userguide/dataexports-edit-export-details.html
- UpdateExport (its sample includes `INCLUDE_SPLIT_COST_ALLOCATION_DATA`); Data Exports access control (`GetExport` is Read): https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_DataExports_UpdateExport.html , https://docs.aws.amazon.com/cur/latest/userguide/bcm-data-exports-access.html
- CloudFormation `AWS::BCMDataExports::Export` (`DataQuery` updates without interruption): https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-bcmdataexports-export-export.html
- Service Authorization Reference, Cost Explorer (`ce:GetPreferences`/`UpdatePreferences` are permission-only): https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscostexplorerservice.html
- ECS usage reports and managed tags: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/usage-reports.html , https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-using-tags.html ; EKS cost monitoring: https://docs.aws.amazon.com/eks/latest/userguide/cost-monitoring-aws.html
- Allocate NAT gateway costs (granularities, dimensions, the CLI commands and the CloudFormation example); networking flexible cost allocation (effective at the association plus 60 minutes, rounded up to the hour; not retroactive; no extra charge); limitations (one policy per resource, 100 policies per Region, only resources your account owns); working with policies (console path); IAM examples; CloudFormation: https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-natgw.html , https://docs.aws.amazon.com/vpc/latest/userguide/networking-flexible-cost-allocation.html , https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-limitations.html , https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-work-with.html , https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-iam-examples.html , https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-cfn.html
- CloudFormation `AWS::EC2::FcaPolicy` (`Ref` returns the ARN; `GetAtt FcaPolicyId`) and `AWS::EC2::FcaPolicyAssociation` (`FcaPolicyId` pattern `^fcap-[a-f0-9]{17}$`): https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-ec2-fcapolicy.html , https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-ec2-fcapolicyassociation.html
- AWS CLI `create-networking-flex-cost-allocation-policy` (policy document fields, `--show-back-enabled | --no-show-back-enabled`, output `FcaPolicyId`): https://docs.aws.amazon.com/cli/latest/reference/ec2/create-networking-flex-cost-allocation-policy.html
- ALB CloudWatch metrics (`RequestCount` by `LoadBalancer, TargetGroup`) and GetMetricData (500 metrics a request): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html , https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html
- EC2 `NetworkInterface` (`status`): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NetworkInterface.html
- Python `decimal` (money arithmetic): https://docs.python.org/3/library/decimal.html

**Where the docs contradicted our assumptions (stage 3, 16 Dec 2026)**
- The split cost allocation preference has no API we can call or read (the `ce:*Preferences` actions are permission-only), so step 1 is a console step and we only know it worked when split lines arrive.
- NAT gateway traffic is split by AWS only with a networking flexible cost allocation policy on each NAT gateway, which the owning account attaches; AWS never splits earlier days (no backfill), and container data starts from the current month.
- The Data Exports pages disagree on whether table configurations can be changed after an export is created (one says no, the edit page and `UpdateExport` say yes); owner test T11 settles it for the in-place stack update.
- The VPC guide says `--show-back-disabled`; the CLI reference gives `--show-back-enabled | --no-show-back-enabled`. We follow the CLI reference (and only use `--show-back-enabled`).
- The Service Authorization Reference did not list the `ec2:*NetworkingFlexCostAllocation*` actions on 16 Dec 2026. The action names in our docs come from the CloudFormation resource schemas' handler permissions (`aws-ec2-fcapolicy.json`, `aws-ec2-fcapolicyassociation.json` in https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip , read 16 Dec 2026) and the VPC guide's IAM examples; the two agree. The template needs the full create, read, update and delete set, not only create and associate (review of #149): see docs/aws-map-permissions.md, "Permissions for the NAT gateway template".

**Stage 4: the diagram (all read 16 Dec 2026)**
- AWS Architecture Icons, package `Icon-package_07312026` (SHA-256 `d2d166c4…dc6526`; "We allow customers and partners to use these toolkits and assets to create architecture diagrams"): https://aws.amazon.com/architecture/icons/
- AWS Trademark Guidelines (updated 5 Nov 2026; §3(b) notice, §5 endorsement, §9 alteration, §15 third-party publications): https://aws.amazon.com/trademark-guidelines/
- draw.io file format (cells 0 and 1, geometry, uncompressed XML, `html=1` labels, the PNG `tEXt` chunk `mxfile`): https://www.drawio.com/docs/reference/file-format/ ; save formats: https://www.drawio.com/doc/faq/save-file-formats
- draw.io XML Schema `mxfile-1.0.xsd` (SHA-256 `905db85d4e8ebec0e91518cdd62982e0afb3f09ebdcaf9e6b1952957a606639a`): https://www.drawio.com/xsd/mxfile-1.0.xsd
- diagrams.net AWS 4 library, `Sidebar-AWS4.js` at jgraph/drawio `dev` 2b09b3e (14 Dec 2026; file SHA-256 `f633e20b…0bc32`), Apache-2.0: https://github.com/jgraph/drawio/blob/dev/src/main/webapp/js/diagramly/sidebar/Sidebar-AWS4.js
- elkjs 0.12.2 (licence "EPL-2.0 OR GPL-3.0-or-later", taken under EPL-2.0; Web Worker usage, `workerFactory`, `terminateWorker()`): https://registry.npmjs.org/elkjs , https://github.com/kieler/elkjs ; Eclipse Public License 2.0: https://www.eclipse.org/legal/epl-2.0/
- ELK options `hierarchyHandling` and `randomSeed`; JSON graph format: https://eclipse.dev/elk/reference/options/org-eclipse-elk-hierarchyHandling.html , https://eclipse.dev/elk/reference/options/org-eclipse-elk-randomSeed.html , https://eclipse.dev/elk/documentation/tooldevelopers/graphdatastructure/jsonformat.html
- Vite static assets (`?url`, hashed names, `public/`): https://vite.dev/guide/assets
- lucide-react (ISC): https://lucide.dev/license
- MDN, SVG as an image; `HTMLCanvasElement.toBlob()`; canvas size limits: https://developer.mozilla.org/en-US/docs/Web/SVG/Guides/SVG_as_an_image , https://developer.mozilla.org/en-US/docs/Web/API/HTMLCanvasElement/toBlob , https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/canvas
- W3C PNG Specification, Third Edition (chunk layout, CRC-32, `tEXt`): https://www.w3.org/TR/png-3/
- WCAG 2.2 (1.1.1, 1.4.1, 1.4.3, 1.4.10, 1.4.11, 2.1.1, 2.4.7, 2.4.11, 2.5.3, 2.5.7): https://www.w3.org/TR/WCAG22/ ; WAI complex images: https://www.w3.org/WAI/tutorials/images/complex/ ; APG keyboard interface (roving tabindex): https://www.w3.org/WAI/ARIA/apg/practices/keyboard-interface/
- xmlschema 4.3.2 (MIT; used only through `uvx` in CI): https://pypi.org/project/xmlschema/

**Where the docs contradicted our assumptions (stage 4, 16 Dec 2026)**
- The ELK worker alone (467 KB gzipped) is larger than the whole app's 300 KB budget; the founder accepted it as a separate download with its own budget (S4-F1).
- draw.io publishes `mxfile-1.0.xsd` with no stated licence; we only download it in CI to validate our files and do not ship it.
- The icons page grants use "to create architecture diagrams", while Trademark Guidelines §15 says AWS gives no authorization for AWS content in third-party publications. Counsel's reading (Q6) remains a launch blocker; `costmap_aws_icons` switches every icon to a neutral glyph.
- The diagrams.net AWS 4 library colours differ from the icon package for the Account and Auto Scaling group (A9).
- Several AWS group colours fail 4.5:1 as text on white, so group labels are in ink and colour stays on outlines and icons.

**Where the docs contradicted our assumptions**
- Resource Explorer is partly on by default now, through the AWS-owned index.
- `ListFunctions` returns environment variables.
- `ViewOnlyAccess` includes reads of secrets-bearing configuration.
- The Graviton page now says "up to 20% less" cost, not "40% better price performance"; 40% is the M6g-vs-M5 claim.
- The Well-Architected ids for decommissioning (now COST03), data transfer (now COST04), scheduling (now COST08) and efficient hardware (now SUS03-BP04) changed on 16 Nov 2026.
- The CUR docs disagree on whether data transfer lines carry a resource id.
- The AWS icons page has no FAQ or usage terms beyond the one grant sentence.

**Anthropic (read 23 Dec 2026; plan Task 26, N1)**
- Pricing (Claude Opus 5.5 and Claude Opus 5.6 $4 / $20 per MTok input / output, cache hits $0.20; Claude Sonnet 5.5 and Claude Sonnet 5.6 $2 / $10, cache hits $0.10; "Start with Claude Opus 5.6 for most workloads"): https://platform.claude.com/docs/en/about-claude/pricing
- Structured outputs (`output_config.format`, check the stop reason before parsing): https://platform.claude.com/docs/en/build-with-claude/structured-outputs
- Server-side fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`; with a schema a refusal can stand with no fallback attempt; the top-level `model` names the model that answered): https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/server-side-fallback , https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/server-side-fallback/responses
- Python SDK `anthropic` 2.25.0, released 22 Dec 2026 (API version 2026-10-21; `Requires-Dist: httpx2<3,>=2.0.0`): https://pypi.org/project/anthropic/2.25.0/

**S5 moves (read 25 Dec 2026; 5b-MOVES PR A)**
- Price List GetProducts and Filter: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html , https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_Filter.html
- Price List bulk files (AmazonRDS 20261218175724, AmazonElastiCache 20261224221232, AWSDataTransfer 20261216201215, eu-west-2): https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/eu-west-2/index.json , https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonElastiCache/current/eu-west-2/index.json , https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/eu-west-2/index.json
- CUR data transfer charges (inter-AZ charged in and out): https://docs.aws.amazon.com/cur/latest/userguide/cur-data-transfers-charges.html
- ElastiCache supported node types: https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/CacheNodes.SupportedTypes.html
- Gateway endpoints; NAT gateway pricing and basics: https://docs.aws.amazon.com/vpc/latest/privatelink/gateway-endpoints.html , https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-pricing.html , https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-basics.html
- NAT gateways, public and private connectivity (public is the default; a private NAT gateway's traffic routed to an internet gateway is dropped), read 25 Dec 2026: https://docs.aws.amazon.com/vpc/latest/userguide/vpc-nat-gateway.html
- RDS Multi-AZ; stopping an RDS instance: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.html , https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html
- Well-Architected REL10-BP01: https://docs.aws.amazon.com/wellarchitected/latest/framework/rel10-bp01.html
- ALB target group health checks (requests go "only to the healthy targets"; with only unhealthy targets the load balancer fails open): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/target-group-health-checks.html
- Trusted Advisor's Idle Load Balancers check ("only checks for Classic Load Balancer type"; context for M10, not R2's test), read again 25 Dec 2026: https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html

**Where the documents disagree (S5 moves, 25 Dec 2026)**
- Idle load balancer: R2 (and M10) call a load balancer idle when it is active with no healthy targets; Trusted Advisor calls one idle on no back-end instances or under 100 requests a day for 7 days, and checks Classic Load Balancers only. The ALB health check page says a target group with only unhealthy targets still gets requests (fail-open), so M10's steps check `RequestCount` before deleting.
- Inter-AZ transfer: the CUR guide charges `DataTransfer-Regional-Bytes` "for both inbound and outbound traffic", while the Price List lists the `xAZ-In`/`xAZ-Out` rows at 0.00. M7's × 2 follows the CUR guide and is stated on the card as an assumption until a real bill (T7/T9) shows the NAT traffic's lines.
- ElastiCache Graviton: the supported node types page lists `cache.m7g`, `m6g`, `r7g`, `r6g` and `t4g` in its tables but names only T4g in a sentence; the features page's Graviton sentence is about R6gd data tiering, which M4 does not offer. M4 cites the node types page.

**S5 moves A2 (read 1 Jan 2027; 5b-MOVES PR A2)**
- Elastic Load Balancing pricing (LCU dimensions "averaged over an hour", "The first 10 processed rules are free", "You are charged only on the dimension with the highest usage", "Each partial Application Load Balancer hour used is billed as a full hour."): https://aws.amazon.com/elasticloadbalancing/pricing/
- ALB CloudWatch metrics (`ConsumedLCUs`: "The number of load balancer capacity units (LCU) used by your load balancer. You pay for the number of LCUs that you use per hour.", always reported, 60-second intervals, dimension `LoadBalancer`): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html
- ALB quotas (rules per ALB excluding default rules 100; target groups per ALB 100, not adjustable; listeners per ALB 50; load balancers per target group 1): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html
- Well-Architected COST06-BP04 "Consider using shared resources" (risk Medium; "You reserve dedicated resources for critical workloads and share resources for less critical ones."): https://docs.aws.amazon.com/wellarchitected/latest/framework/cost06-bp04.html
- Regional NAT gateways (automatic and manual mode; no subnet; "Regional NAT gateways do not support private NAT"): https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateways-regional.html
- EC2 API `NatGateway` (`availabilityMode`, `autoProvisionZones`, `autoScalingIps`, `routeTableId`) and `NatGatewayAddress` (`availabilityZone`); `DescribeNatGateways`: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NatGateway.html , https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_NatGatewayAddress.html , https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeNatGateways.html
- Amazon VPC pricing (a regional NAT gateway is charged for each hour it is configured in each Availability Zone): https://aws.amazon.com/vpc/pricing/
- NAT gateways, public and private connectivity (a private NAT gateway's traffic routed to an internet gateway is dropped): https://docs.aws.amazon.com/vpc/latest/userguide/vpc-nat-gateway.html

**S5 moves A2, review round 1 (read 1 Jan 2027; PR #279)**
- Elastic Load Balancing pricing, rule evaluations ("The first 10 processed rules are free (Rule evaluations = Request rate * (Number of rules processed - 10 free rules)"; "1,000 rule evaluations per second"; "If you have 10 or fewer rules configured, the rule evaluations dimension is ignored in LCU computation"; "For simplicity, assume that all configured rules are processed for a request"): https://aws.amazon.com/elasticloadbalancing/pricing/
- ALB CloudWatch metrics (`RequestCount` "only incremented for requests where the load balancer node was able to choose a target", "Reported if there are registered targets"; `RuleEvaluations` "The default rule is not counted"; `ReservedLCUs` "if 500 LCUs are reserved for an hour, the per-minute metric will be 8.33 LCUs"): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html
- Monitor LCU reservation ("the one-hour total for `ReservedLCUs` is 6,000, and the one-minute total is 100"): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/monitor-capacity-unit-reservation.html
- Listener rules ("Rules are evaluated in priority order, from the lowest value to the highest value. The default rule is evaluated last."): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/listener-rules.html
- ALB quotas, again ("Targets per Application Load Balancer" 1,000, adjustable; "Number of listeners using mTLS in verify mode, per load balancer." 2, not adjustable): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html
- AWS WAF associations ("You can associate each AWS resource with only one protection pack (web ACL)."): https://docs.aws.amazon.com/waf/latest/developerguide/web-acl-associating-aws-resource.html
- ELB API `LoadBalancer` (`IpAddressType`: `ipv4`, `dualstack`, `dualstack-without-public-ipv4`): https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_LoadBalancer.html
- ALB attributes (connection idle timeout, HTTP client keepalive duration, deletion protection, desync mitigation mode, host header preservation): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/edit-load-balancer-attributes.html
- Procrastinate queueing locks ("`queueing_lock` allows a single job in `todo` status. Meanwhile, it allows multiple jobs to be in `doing` status.") and locks (`mutex`: a job scheduled for later steps aside): https://procrastinate.readthedocs.io/en/stable/howto/advanced/queueing_locks.html , https://procrastinate.readthedocs.io/en/stable/howto/advanced/locks.html

**S5 moves A2, review round 2 (read 1 Jan 2027; PR #279)**
- ALB CloudWatch metrics, the requests a load balancer answers itself (`HTTP_Fixed_Response_Count` "The number of fixed-response actions that were successful"; `HTTP_Redirect_Count` "The number of redirect actions that were successful"; `HTTPCode_ELB_5XX_Count` "The number of HTTP 5XX server error codes that originate from the load balancer", and its 3XX and 4XX twins; each "Reporting criteria: There is a nonzero value", statistic `Sum`, dimension `LoadBalancer`; "If there are no requests flowing through the load balancer or no data for a metric, the metric is not reported"): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html
- Procrastinate, cancel a job ("We can cancel a job that has not yet been processed by a worker."; "A cancelled job can also be deleted from the database.", `cancel_job_by_id(..., delete_job=True)`); the installed 3.12's `procrastinate_cancel_job_v1(job_id, abort, delete_job)` (`procrastinate/sql/schema.sql`) deletes a job only while it is `todo`: https://procrastinate.readthedocs.io/en/stable/howto/advanced/cancellation.html

**Dates (read 31 Dec 2026; amendment above)**
- PostgreSQL 16, Date/Time Types §8.5.1.3 (a `timestamptz` is output in the current `TimeZone`): https://www.postgresql.org/docs/16/datatype-datetime.html
- PostgreSQL 16, Date/Time Functions §9.9.5 (`current_date` and `now()` are based on the start of the current transaction; with §8.5.1.3, which shows a `timestamptz` in the session's `TimeZone`, `current_date` is the session's date, as a check on 16.14 with `SET TimeZone` showed): https://www.postgresql.org/docs/16/functions-datetime.html
- PostgreSQL 16, Client Connection Defaults (`TimeZone`; initdb sets it from the system's zone): https://www.postgresql.org/docs/16/runtime-config-client.html
- psycopg 3, Adapting basic Python types, date/time (a `timestamptz` comes back in the connection's zone): https://www.psycopg.org/psycopg3/docs/basic/adapt.html
- psycopg 3.3.10 source, `psycopg/_tz.py` `get_tzinfo` (a zone Python cannot map: a warning, "unknown PostgreSQL timezone", and UTC; the docs page does not say this)
- Python, datetime (`astimezone`, `date`): https://docs.python.org/3/library/datetime.html
