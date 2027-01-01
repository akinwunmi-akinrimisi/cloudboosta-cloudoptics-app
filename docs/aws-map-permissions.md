# Application map permissions

What the optional `CloudopticsMapReader` role (CloudFormation template 2.1.0, scaling reads from 2.3.0; parameter `EnableApplicationMap`) may call, and what it is explicitly refused. The role is created only when a customer sets `EnableApplicationMap` to `true`; setting it back to `false` deletes it. Source of truth: `infra/cloudformation/cloudoptics-access.yaml` (policy `cloudoptics-map-read`), mirrored in `resource-role.yaml` and in `apps/api/src/cloudoptics/costmap/permissions.py`. Design: ADR-023; scaling reads ADR-024 §1.

Every action is read-only configuration: no object, table, queue-message, log or secret data. Access levels are as the Service Authorization Reference classifies them, and each service links to its page there.

## Allowed

| Action | Access level | Service Authorization Reference |
|---|---|---|
| `apigateway:GET` | Read | [apigateway](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonapigateway.html) |
| `cloudformation:ListStackResources` | List | [cloudformation](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscloudformation.html) |
| `cloudformation:ListStacks` | List | [cloudformation](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscloudformation.html) |
| `dynamodb:DescribeTable` | List | [dynamodb](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazondynamodb.html) |
| `dynamodb:ListTables` | List | [dynamodb](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazondynamodb.html) |
| `ec2:DescribeAddresses` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeAvailabilityZones` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeEgressOnlyInternetGateways` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeInstances` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeInternetGateways` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeNatGateways` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeNetworkInterfaces` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeRegions` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeRouteTables` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeSecurityGroupRules` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeSecurityGroups` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeSubnets` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeTransitGatewayAttachments` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeVolumes` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeVpcEndpoints` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeVpcPeeringConnections` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ec2:DescribeVpcs` | List | [ec2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2.html) |
| `ecs:DescribeClusters` | List | [ecs](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerservice.html) |
| `ecs:DescribeServices` | List | [ecs](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerservice.html) |
| `ecs:ListClusters` | List | [ecs](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerservice.html) |
| `ecs:ListServices` | List | [ecs](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerservice.html) |
| `eks:DescribeCluster` | List | [eks](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelastickubernetesservice.html) |
| `eks:DescribeNodegroup` | List | [eks](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelastickubernetesservice.html) |
| `eks:ListClusters` | List | [eks](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelastickubernetesservice.html) |
| `eks:ListNodegroups` | List | [eks](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelastickubernetesservice.html) |
| `elasticache:DescribeCacheClusters` | List | [elasticache](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticache.html) |
| `elasticache:DescribeCacheSubnetGroups` | List | [elasticache](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticache.html) |
| `elasticache:DescribeReplicationGroups` | List | [elasticache](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticache.html) |
| `elasticache:DescribeServerlessCaches` | List | [elasticache](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticache.html) |
| `elasticache:ListTagsForResource` | Read | [elasticache](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticache.html) |
| `elasticloadbalancing:DescribeListeners` | List | [elasticloadbalancing](https://docs.aws.amazon.com/service-authorization/latest/reference/list_elasticloadbalancingv2.html) |
| `elasticloadbalancing:DescribeLoadBalancers` | List | [elasticloadbalancing](https://docs.aws.amazon.com/service-authorization/latest/reference/list_elasticloadbalancingv2.html) |
| `elasticloadbalancing:DescribeRules` | List | [elasticloadbalancing](https://docs.aws.amazon.com/service-authorization/latest/reference/list_elasticloadbalancingv2.html) |
| `elasticloadbalancing:DescribeTags` | List | [elasticloadbalancing](https://docs.aws.amazon.com/service-authorization/latest/reference/list_elasticloadbalancingv2.html) |
| `elasticloadbalancing:DescribeTargetGroups` | List | [elasticloadbalancing](https://docs.aws.amazon.com/service-authorization/latest/reference/list_elasticloadbalancingv2.html) |
| `elasticloadbalancing:DescribeTargetHealth` | List | [elasticloadbalancing](https://docs.aws.amazon.com/service-authorization/latest/reference/list_elasticloadbalancingv2.html) |
| `lambda:ListEventSourceMappings` | List | [lambda](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awslambda.html) |
| `rds:DescribeDBClusters` | List | [rds](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html) |
| `rds:DescribeDBInstances` | List | [rds](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html) |
| `rds:DescribeDBSubnetGroups` | List | [rds](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html) |
| `rds:ListTagsForResource` | Read | [rds](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonrds.html) |
| `resource-explorer-2:GetView` | Read | [resource-explorer-2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsresourceexplorer.html) |
| `resource-explorer-2:ListResources` | List | [resource-explorer-2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsresourceexplorer.html) |
| `resource-explorer-2:ListViews` | List | [resource-explorer-2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsresourceexplorer.html) |
| `resource-explorer-2:Search` | Read | [resource-explorer-2](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsresourceexplorer.html) |
| `route53:ListHostedZones` | List | [route53](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonroute53.html) |
| `s3:GetBucketLocation` | Read | [s3](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazons3.html) |
| `s3:GetBucketTagging` | Read | [s3](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazons3.html) |
| `s3:ListAllMyBuckets` | List | [s3](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazons3.html) |
| `servicecatalog:GetApplication` | Read | [servicecatalog](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsservicecatalog.html) |
| `servicecatalog:ListApplications` | List | [servicecatalog](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsservicecatalog.html) |
| `sns:ListTopics` | List | [sns](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonsns.html) |
| `sqs:GetQueueAttributes` | Read | [sqs](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonsqs.html) |
| `sqs:ListQueues` | List | [sqs](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonsqs.html) |
| `tag:GetResources` | Read | [tag](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsresourcegroupstaggingapi.html) |

`apigateway:GET` is limited to the list paths `/restapis`, `/apis` and `/vpclinks`.

## Scaling settings (template 2.3.0)

> **Published 24 Dec 2026 (owner action O1).** Customers get 2.3.0 from the hosted bucket and `/cfn`, the security page and the app describe it, and the app shows 2.3.0 as the latest version (`CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED`). The publishing steps are in `infra/cloudformation/published/README.md`.

Template 2.3.0 adds one statement to the map role, `Sid: ScalingConfiguration` (ADR-024 §1.2). The resource and billing roles do not change, so a billing-only connection sees no permission change. Access levels and resource types are from the Service Authorization Reference JSON (read 20 Dec 2026): none of the nine Describe and forecast actions has a resource type, so `Resource` is `"*"`; `lambda:GetFunctionScalingConfig` takes a function ARN in your own account. Response fields are from each API reference page (read 20 Dec 2026, DC26 to DC28). Only the fields under "What we keep" are stored (`ALLOWED_FIELDS` in `apps/api/src/cloudoptics/costmap/scaling.py`; a test fails if any other field reaches the database).

| Action | Access level | Service Authorization Reference | What we keep | Never stored |
|---|---|---|---|---|
| `autoscaling:DescribeAutoScalingGroups` | List | [autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html) | Min, max and desired size, default cooldown and instance warmup, subnets, each instance's ID, type, Availability Zone and lifecycle state, the launch template ID and version, the mixed instances policy, capacity rebalance and the warm pool configuration | Tags, group and launch configuration names, ARNs, load balancer and target group lists, and every other field. The response has no user data field (the launch template holds it, and the map role is denied every launch template and launch configuration read) |
| `autoscaling:DescribePolicies` | List | [autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html) | Each policy's type, adjustment settings, step adjustments, cooldown, estimated warmup and whether it is enabled; from target tracking and predictive scaling only the numbers and set values (target value, scale-in switch, predefined metric type, a custom metric's statistic and unit, mode, buffer time, max-capacity behaviour and buffer) | Policy names and ARNs, alarm names and ARNs, custom metric names, namespaces, dimensions, labels and math expressions, and `ResourceLabel` (it holds your load balancer and target group names) |
| `autoscaling:DescribeScheduledActions` | List | [autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html) | Recurrence, time zone, start and end time, min, max and desired size | Action names and ARNs |
| `autoscaling:DescribeWarmPool` | List | [autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html) | Warm pool min size, max prepared capacity, pool state, status and reuse policy; each warm instance's ID, type, Availability Zone and lifecycle state | Image IDs, launch configuration and template names, health and protection flags |
| `autoscaling:DescribeScalingActivities` | List | [autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html) | Start and end time, status code, and the description cut to 200 characters (one page of at most 100 activities per group) | `Cause`, `Details`, `StatusMessage` (free text), activity IDs and ARNs |
| `application-autoscaling:DescribeScalableTargets` | Read | [application-autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_applicationautoscaling.html) | Service namespace, scalable dimension, min and max capacity, suspended state and predicted capacity, for ECS services, DynamoDB tables, Aurora replicas and Lambda provisioned concurrency | `RoleARN`, target ARNs, creation time; the resource ID is used to find the node, not stored, except its last part for a DynamoDB index (`index/<name>`) or a Lambda alias or version (the qualifier), kept on this read, the policies and the scheduled actions so they match the right target |
| `application-autoscaling:DescribeScalingPolicies` | Read | [application-autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_applicationautoscaling.html) | Policy type, scalable dimension; from target tracking, step and predictive scaling only the numbers and set values (target value, cooldowns, scale-in switch, predefined metric type, a custom metric's statistic and unit, adjustment type and steps, mode, buffer time, max-capacity behaviour and buffer) | Policy names and ARNs, alarm names and ARNs, creation time, custom metric names, namespaces, dimensions, labels and math expressions, and `ResourceLabel` |
| `application-autoscaling:DescribeScheduledActions` | Read | [application-autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_applicationautoscaling.html) | Schedule, time zone, start and end time, scalable dimension, min and max capacity | Action names and ARNs, creation time |
| `application-autoscaling:GetPredictiveScalingForecast` | List | [application-autoscaling](https://docs.aws.amazon.com/service-authorization/latest/reference/list_applicationautoscaling.html) | The hourly load and capacity forecast (timestamps and values) and when it was made, for ECS services with a predictive scaling policy | The metric specification (metric names, dimensions, labels and expressions) |
| `lambda:GetFunctionScalingConfig` | Read | [lambda](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awslambda.html) | `MinExecutionEnvironments` and `MaxExecutionEnvironments`, applied and requested, for Lambda Managed Instances functions | The function ARN. No environment variables or code: those come only from the denied `GetFunction*` reads. Not called yet: the call needs a version number or `$LATEST.PUBLISHED` as `Qualifier` (pattern `(\$LATEST\.PUBLISHED\|[0-9]+)`, read 20 Dec 2026), and the map role cannot tell which functions are Managed Instances ones because `GetFunctionConfiguration` and `ListFunctions` are denied. Each function's row says `not_called`, reason `lmi_unknown`, until a later stage supplies them |

## Denied

An explicit Deny wins over any Allow, including a broad policy such as `ViewOnlyAccess` attached later. Each pattern is refused because the documented response can carry secrets or personal data.

| Pattern | Why it is refused |
|---|---|
| `cloudformation:DescribeStacks` | Parameter values that are not `NoEcho`, and outputs. |
| `cloudformation:GetTemplate` | Template bodies. |
| `cloudfront:GetDistribution*` | Origin `CustomHeaders`, often used as a shared secret. |
| `cloudfront:ListDistributions` | Origin `CustomHeaders`, often used as a shared secret. |
| `dynamodb:BatchGetItem` | Table data. |
| `dynamodb:ExportTableToPointInTime` | Copies table data out. |
| `dynamodb:GetItem` | Table data. |
| `dynamodb:GetRecords` | Stream data. |
| `dynamodb:Query` | Table data. |
| `dynamodb:Scan` | Table data. |
| `ec2:DescribeInstanceAttribute` | User data. |
| `ec2:DescribeLaunchTemplateVersions` | User data. |
| `ec2:GetConsoleOutput` | Console output can hold secrets. |
| `ec2:GetConsoleScreenshot` | Screenshots of the instance. |
| `ec2:GetLaunchTemplateData` | User data. |
| `ec2:GetPasswordData` | Windows administrator passwords. |
| `ecs:DescribeTaskDefinition` | Container `environment` values. |
| `kms:Decrypt` | Decrypts customer data. |
| `lambda:GetFunction` | The response includes `Environment.Variables` and a code download link. |
| `lambda:GetFunctionCodeSigningConfig`, `lambda:GetFunctionConcurrency`, `lambda:GetFunctionEventInvokeConfig`, `lambda:GetFunctionRecursionConfig`, `lambda:GetFunctionUrlConfig` | Function configuration the map does not use; denied so that no Lambda configuration is read (ADR-023 Q2). Listed by exact name, not `lambda:GetFunction*`, because that wildcard would also deny the allowed `lambda:GetFunctionScalingConfig`. |
| `lambda:GetFunctionConfiguration` | The response includes `Environment.Variables`. |
| `lambda:ListFunctions` | The response includes `Environment.Variables`. |
| `lambda:ListVersionsByFunction` | Each version's full configuration, `Environment.Variables` included. |
| `lambda:GetDurableExecution` | "Retrieves detailed information about a specific durable execution, including its current status, input payload, result or error information" ([API reference](https://docs.aws.amazon.com/lambda/latest/api/API_GetDurableExecution.html), read 20 Dec 2026) |
| `lambda:GetDurableExecutionHistory` | Events with "execution data such as step results and callback payloads" ([API reference](https://docs.aws.amazon.com/lambda/latest/api/API_GetDurableExecutionHistory.html), read 20 Dec 2026) |
| `lambda:GetDurableExecutionState` | Operations with `InputPayload`, `Result` and `Error` ([API reference](https://docs.aws.amazon.com/lambda/latest/api/API_GetDurableExecutionState.html), read 20 Dec 2026) |
| `lambda:ListDurableExecutionsByFunction` | Execution names you choose, with status and times; not needed for the map ([API reference](https://docs.aws.amazon.com/lambda/latest/api/API_ListDurableExecutionsByFunction.html), read 20 Dec 2026) |
| `lambda:GetDurableExecutionJob`, `lambda:ListDurableExecutionJobs` | A stop job's `StopReason` (text you write) and `FailureReason`; not needed for the map ([API reference](https://docs.aws.amazon.com/lambda/latest/api/API_GetDurableExecutionJob.html), read 20 Dec 2026). A test derives every durable execution read from the Service Authorization Reference, so a new one must be denied too |
| `lambda:GetLayerVersion` | `Content.Location`: "A link to the layer archive in Amazon S3 that is valid for 10 minutes." ([LayerVersionContentOutput](https://docs.aws.amazon.com/lambda/latest/api/API_LayerVersionContentOutput.html), read 20 Dec 2026) |
| `autoscaling:DescribeLaunchConfigurations` | `UserData`. |
| `ecs:DescribeTasks` | `overrides.containerOverrides[].environment`: "The environment variables to send to the container." ([ContainerOverride](https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerOverride.html), read 20 Dec 2026) |
| `apprunner:DescribeService` | `RuntimeEnvironmentVariables`: "Environment variables that are available to your running App Runner service." ([ImageConfiguration](https://docs.aws.amazon.com/apprunner/latest/api/API_ImageConfiguration.html), read 20 Dec 2026) |
| `amplify:GetApp` | `basicAuthCredentials`: "The basic authorization credentials for branches for the Amplify Hosting app." and `environmentVariables`. ([App](https://docs.aws.amazon.com/amplify/hosting/APIReference/API_App.html), read 20 Dec 2026) |
| `batch:DescribeJobDefinitions` | `containerProperties.environment`: "The environment variables to pass to a container." ([ContainerProperties](https://docs.aws.amazon.com/batch/latest/APIReference/API_ContainerProperties.html), read 20 Dec 2026) |
| `elasticbeanstalk:DescribeConfigurationSettings` | `OptionSettings[].Value`: "The current value for the configuration option." Environment properties are option settings. ([ConfigurationOptionSetting](https://docs.aws.amazon.com/elasticbeanstalk/latest/api/API_ConfigurationOptionSetting.html), read 20 Dec 2026) |
| `lightsail:GetContainerServiceDeployments` | `containers.environment`: "The environment variables of the container." ([Container](https://docs.aws.amazon.com/lightsail/2016-11-28/api-reference/API_Container.html), read 20 Dec 2026) |
| `logs:StartQuery`, `logs:GetQueryResults` | Log contents through CloudWatch Logs Insights. |
| `eks:AccessKubernetesApi` | Kubernetes objects, Secrets included. |
| `logs:FilterLogEvents` | Log contents. |
| `logs:GetLogEvents` | Log contents. |
| `route53:ListResourceRecordSets` | Record contents. |
| `s3:GetObject*` | Object contents. |
| `s3:ListBucket*` | Object names can carry personal data. |
| `s3:ListMultipartUploadParts` | Upload contents. |
| `secretsmanager:GetSecretValue` | Secret values. |
| `sns:GetSubscriptionAttributes` | Subscription endpoints. |
| `sns:ListSubscriptions*` | Subscription endpoints: email addresses and phone numbers. |
| `sqs:ReceiveMessage` | Message bodies. |
| `ssm:GetParameter*` | Parameter values, often secrets. |
| `apigateway:GET` on `/apikeys*` | `GetApiKeys` can return key values (`includeValues`). |

## Calls the map makes with your other Cloudoptics roles

From stage 3 (cost per application) the map makes these calls with roles you already have. No role gains a permission: every action was already granted for other features. Source of truth: `ROLE_OPERATIONS` in `apps/api/src/cloudoptics/costmap/permissions.py`; tests check each action is in the role's policy.

| Action | Role | Why | Access level | Service Authorization Reference |
|---|---|---|---|---|
| `cloudwatch:GetMetricData` | Resource role (`ResourceRole`) | ALB `RequestCount` per target group over the cost period, to split a shared load balancer by requests. Counted against the same daily metrics budget as usage metrics, and read once per period. Also the early spike warning (ADR-039), only while a workspace admin has it on and within the CloudWatch limit you accepted: hourly Amazon Bedrock token counts, EC2 On-Demand vCPUs (`AWS/Usage`) and NAT gateway bytes. | Read | [cloudwatch](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazoncloudwatch.html) |
| `cloudwatch:ListMetrics` | Resource role (`ResourceRole`) | Deployment advice only, after you accept the CloudWatch charge: which instances publish CloudWatch agent memory metrics (`CWAgent`) and which ECS services publish Container Insights, so the profile asks only for metrics that exist. Also the early spike warning (ADR-039), hourly while it is on: which Bedrock models, vCPU classes and NAT gateways had data in the last three hours. ListMetrics is billed as an ordinary API request, not per metric. | List | [cloudwatch](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazoncloudwatch.html) |
| `bcm-data-exports:GetExport` | Billing role (`BillingRole`) | Whether your CUR 2.0 export includes split cost allocation data (`INCLUDE_SPLIT_COST_ALLOCATION_DATA`). | Read | [bcm-data-exports](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awsbillingandcostmanagementdataexports.html) |
| `compute-optimizer:GetEnrollmentStatus` | Resource role (`ResourceRole`) | Deployment advice, once a month and only while it is switched on: whether the account has opted in to AWS Compute Optimizer. If it has not, nothing else is asked. Granted by `compute-optimizer:Get*`. | List | [compute-optimizer](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscomputeoptimizer.html) |
| `compute-optimizer:GetEC2InstanceRecommendations` | Resource role (`ResourceRole`) | Compute Optimizer's own sizing finding for the EC2 instances in an application, to compare with ours. AWS also requires `ec2:DescribeInstances`, which this role already has. Granted by `compute-optimizer:Get*`. | List | [compute-optimizer](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscomputeoptimizer.html) |
| `compute-optimizer:GetECSServiceRecommendations` | Resource role (`ResourceRole`) | The same for ECS services. AWS also requires `ecs:ListClusters` and `ecs:ListServices`, which this role already has. Granted by `compute-optimizer:Get*`. Auto Scaling groups and Lambda functions are not read: AWS requires `autoscaling:DescribeAutoScalingGroups` or `lambda:ListFunctions` for those, and this role has neither. | List | [compute-optimizer](https://docs.aws.amazon.com/service-authorization/latest/reference/list_awscomputeoptimizer.html) |

## What you change yourself (optional, never done by Cloudoptics)

AWS split cost allocation data is optional (ADR-023, founder Q5). Cloudoptics never changes your AWS settings: you make these changes, and the app shows the steps under Applications > Container and NAT gateway costs from AWS. None of them gives Cloudoptics a new permission.

| Change | Where | What it needs from you | Source |
|---|---|---|---|
| Turn on **Split cost allocation data** (Amazon ECS, Amazon EKS, Networking flexible cost allocation) | Billing and Cost Management > Cost Management preferences, in the management (or standalone) account | Billing console access. AWS has no API we could call or read for this preference. | [Enabling split cost allocation data](https://docs.aws.amazon.com/cur/latest/userguide/enabling-split-cost-allocation-data.html) |
| Set `IncludeSplitCostAllocationData` to `true` on the `cloudoptics-access` stack (template 2.2.0) | CloudFormation, Update stack | Permission to update the stack. It changes only the stack's own CUR 2.0 export (`INCLUDE_SPLIT_COST_ALLOCATION_DATA`); no IAM change. | [Data Exports table configurations](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html) |
| Add a cost allocation policy to a NAT gateway, by hand or with the optional template `infra/cloudformation/nat-cost-allocation.yaml` (served as `/cfn/nat-cost-allocation.yaml`) | The account and Region that own the NAT gateway | The template creates one `AWS::EC2::FcaPolicy` (`NetworkResourceType: natgw`, granularity `eni`, dimensions `data-transfer` and `data-processing`, showback on) and one `AWS::EC2::FcaPolicyAssociation` for the NAT gateway you name. It has no IAM role and grants Cloudoptics nothing. The person running it needs the permissions listed under [Permissions for the NAT gateway template](#permissions-for-the-nat-gateway-template). | [Allocate NAT gateway costs](https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-natgw.html), [AWS::EC2::FcaPolicy](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-ec2-fcapolicy.html), [AWS::EC2::FcaPolicyAssociation](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-ec2-fcapolicyassociation.html), [IAM examples](https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-iam-examples.html) |

A NAT gateway can have one policy at a time, a policy up to 100 resources, and an account up to 100 policies per Region. You can only associate resources your account owns, so in a shared VPC the networking account adds the policy. AWS applies the split from about an hour after the association, never to earlier days, at no extra charge. Without a policy, Cloudoptics splits NAT gateway costs by its own estimate (running network interfaces per application) and says so.

### Permissions for the NAT gateway template

CloudFormation runs the template with the permissions of the person who creates the stack (the template uses no service role). It needs these to create the stack, read the resources back, update the policy, and remove both resources when the stack is rolled back or deleted. The list is the handler permissions in the CloudFormation resource schemas for `AWS::EC2::FcaPolicy` and `AWS::EC2::FcaPolicyAssociation` (read 16 Dec 2026). It matches the VPC user guide's "Full access" and "Permissions to associate resources" examples, except `ec2:GetNetworkingFlexCostAllocationPolicyVersions` (in the guide's examples, not used by CloudFormation) and `ec2:DeleteTags` (used by CloudFormation only when tags change on update).

| When | Actions |
|---|---|
| Create the policy | `ec2:CreateNetworkingFlexCostAllocationPolicy`, `ec2:CreateTags` |
| Associate it with the NAT gateway | `ec2:AssociateNetworkingFlexCostAllocationPolicy`, `ec2:DescribeNatGateways`, `ec2:DescribeInstances`, `ec2:DescribeSubnets`, `ec2:DescribeVpcs`, `ec2:DescribeVpcPeeringConnections` |
| Read back (create, update, drift) | `ec2:DescribeNetworkingFlexCostAllocationPolicies`, `ec2:DescribeNetworkingFlexCostAllocationPolicyAssociations` |
| Update the policy | `ec2:ModifyNetworkingFlexCostAllocationPolicy`, `ec2:CreateTags`, `ec2:DeleteTags` |
| Roll back or delete the stack | `ec2:DisassociateNetworkingFlexCostAllocationPolicy`, `ec2:DeleteNetworkingFlexCostAllocationPolicies` |
| The stack itself | `cloudformation:CreateStack`, `cloudformation:UpdateStack`, `cloudformation:DeleteStack`, `cloudformation:DescribeStacks`, `cloudformation:DescribeStackEvents` (the console also uses the change-set actions) |

Changing the NAT gateway ID replaces the association (every association property is create-only). The Service Authorization Reference did not list the `ec2:*NetworkingFlexCostAllocation*` actions yet on 16 Dec 2026; the names come from the resource schemas and the VPC user guide.

Sources (read 16 Dec 2026): [CloudFormation resource schemas](https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip) (`aws-ec2-fcapolicy.json`, `aws-ec2-fcapolicyassociation.json`, `handlers`), [Networking Flexible Cost Allocation policy examples](https://docs.aws.amazon.com/vpc/latest/userguide/networking-flex-cost-allocation-iam-examples.html).
