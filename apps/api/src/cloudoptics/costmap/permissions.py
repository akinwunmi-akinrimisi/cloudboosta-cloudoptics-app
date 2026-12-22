"""What the application map role may call (ADR-023 section 2, template 2.1.0; ADR-024 section 1,
template 2.3.0).

MAP_ACTIONS and MAP_DENIED mirror the `cloudoptics-map-read` policy in
infra/cloudformation/cloudoptics-access.yaml; tests/test_cfn_map_role.py fails when they drift.
OPERATION_ACTION maps (boto3 service name, botocore operation name) to the IAM action that call
needs, so a test hook can prove the collectors never call anything outside MAP_ACTIONS.
STS AssumeRole is not listed: we assume the role from our own side.

ROLE_OPERATIONS lists, per Cloudoptics role, the calls the cost map makes with it. The map role
is OPERATION_ACTION. From stage 3 the map also reads ALB request counts with the customer's
existing resource role (``cloudwatch:GetMetricData``, already granted for usage metrics) and
reads the export definition with the existing billing role (``bcm-data-exports:GetExport``,
already granted for setup checks). No new permission is added to any role.

Template 2.3.0 (ADR-024 section 1, amendment X1) adds SCALING_ACTIONS to the map role only, in
one statement ``Sid: ScalingConfiguration``; the resource and billing roles are unchanged, so a
billing-only connection sees no permission change. Because an explicit Deny beats any Allow, the
map role's ``lambda:GetFunction*`` Deny would also block ``lambda:GetFunctionScalingConfig``: it
is replaced by LAMBDA_DENIED_EXACT, the exact names (checked against the pinned Service
Authorization Reference JSON in tests/data, 20 Dec 2026).
"""

from typing import Literal

# ADR-024 section 1.2: the scaling settings S5b reads, all on the map role. Every one is a List or
# Read action with no resource type of its own except GetFunctionScalingConfig (function ARN),
# so the statement's Resource is "*" (Service Authorization Reference JSON, 20 Dec 2026).
SCALING_ACTIONS: frozenset[str] = frozenset(
    {
        "autoscaling:DescribeAutoScalingGroups",
        "autoscaling:DescribePolicies",
        "autoscaling:DescribeScheduledActions",
        "autoscaling:DescribeWarmPool",
        "autoscaling:DescribeScalingActivities",
        "application-autoscaling:DescribeScalableTargets",
        "application-autoscaling:DescribeScalingPolicies",
        "application-autoscaling:DescribeScheduledActions",
        "application-autoscaling:GetPredictiveScalingForecast",
        "lambda:GetFunctionScalingConfig",
    }
)

# ADR-024 section 1.3: Lambda reads the map role never makes, by exact name. The seven
# GetFunction* actions other than GetFunctionScalingConfig (environment variables, a code download
# link, or configuration S5b does not use), ListFunctions (environment variables), GetLayerVersion
# (a 10-minute layer download link) and ListVersionsByFunction (each version's full configuration,
# environment variables included; found in the 2.3.0 review, not in the ADR's table).
LAMBDA_DENIED_EXACT: tuple[str, ...] = (
    "lambda:GetFunction",
    "lambda:GetFunctionCodeSigningConfig",
    "lambda:GetFunctionConcurrency",
    "lambda:GetFunctionConfiguration",
    "lambda:GetFunctionEventInvokeConfig",
    "lambda:GetFunctionRecursionConfig",
    "lambda:GetFunctionUrlConfig",
    "lambda:ListFunctions",
    "lambda:GetLayerVersion",
    "lambda:ListVersionsByFunction",
    # Durable execution reads return run data: input payloads, results, errors, execution
    # names, and stop jobs' free-text reasons (API reference pages, read 20 Dec 2026; review
    # M1 and N3 of #164). tests/test_cfn_map_role.py derives the list from the reference JSON.
    "lambda:GetDurableExecution",
    "lambda:GetDurableExecutionHistory",
    "lambda:GetDurableExecutionState",
    "lambda:ListDurableExecutionsByFunction",
    "lambda:GetDurableExecutionJob",
    "lambda:ListDurableExecutionJobs",
)

# Allowed: configuration reads only, no wildcard verbs. apigateway:GET is limited to the list paths
# in the template.
MAP_ACTIONS: frozenset[str] = frozenset(
    {
        "ec2:DescribeRegions",
        "ec2:DescribeAvailabilityZones",
        "ec2:DescribeVpcs",
        "ec2:DescribeSubnets",
        "ec2:DescribeRouteTables",
        "ec2:DescribeInternetGateways",
        "ec2:DescribeEgressOnlyInternetGateways",
        "ec2:DescribeNatGateways",
        "ec2:DescribeVpcEndpoints",
        "ec2:DescribeVpcPeeringConnections",
        "ec2:DescribeTransitGatewayAttachments",
        "ec2:DescribeSecurityGroups",
        "ec2:DescribeSecurityGroupRules",
        "ec2:DescribeNetworkInterfaces",
        "ec2:DescribeInstances",
        "ec2:DescribeVolumes",
        "ec2:DescribeAddresses",
        "elasticloadbalancing:DescribeLoadBalancers",
        "elasticloadbalancing:DescribeListeners",
        "elasticloadbalancing:DescribeRules",
        "elasticloadbalancing:DescribeTargetGroups",
        "elasticloadbalancing:DescribeTargetHealth",
        "elasticloadbalancing:DescribeTags",
        "ecs:ListClusters",
        "ecs:DescribeClusters",
        "ecs:ListServices",
        "ecs:DescribeServices",
        "eks:ListClusters",
        "eks:DescribeCluster",
        "eks:ListNodegroups",
        "eks:DescribeNodegroup",
        "lambda:ListEventSourceMappings",
        "rds:DescribeDBInstances",
        "rds:DescribeDBClusters",
        "rds:DescribeDBSubnetGroups",
        "rds:ListTagsForResource",
        "elasticache:DescribeCacheClusters",
        "elasticache:DescribeReplicationGroups",
        "elasticache:DescribeCacheSubnetGroups",
        "elasticache:DescribeServerlessCaches",
        "elasticache:ListTagsForResource",
        "dynamodb:ListTables",
        "dynamodb:DescribeTable",
        "s3:ListAllMyBuckets",
        "s3:GetBucketLocation",
        "s3:GetBucketTagging",
        "sqs:ListQueues",
        "sqs:GetQueueAttributes",
        "sns:ListTopics",
        "route53:ListHostedZones",
        "apigateway:GET",
        "cloudformation:ListStacks",
        "cloudformation:ListStackResources",
        "tag:GetResources",
        "servicecatalog:ListApplications",
        "servicecatalog:GetApplication",
        "resource-explorer-2:ListResources",
        "resource-explorer-2:Search",
        "resource-explorer-2:GetView",
        "resource-explorer-2:ListViews",
        *SCALING_ACTIONS,
    }
)

# Denied even if someone later attaches a broad policy such as ViewOnlyAccess. The /apikeys deny on
# apigateway:GET is scoped by resource, so it is not a pattern here.
MAP_DENIED: frozenset[str] = frozenset(
    {
        "s3:GetObject*",
        "s3:ListBucket*",
        "s3:ListMultipartUploadParts",
        "dynamodb:GetItem",
        "dynamodb:BatchGetItem",
        "dynamodb:Query",
        "dynamodb:Scan",
        "dynamodb:GetRecords",
        "dynamodb:ExportTableToPointInTime",
        "secretsmanager:GetSecretValue",
        "ssm:GetParameter*",
        "kms:Decrypt",
        *LAMBDA_DENIED_EXACT,
        "ecs:DescribeTaskDefinition",
        "ecs:DescribeTasks",
        "autoscaling:DescribeLaunchConfigurations",
        "ec2:DescribeInstanceAttribute",
        "ec2:DescribeLaunchTemplateVersions",
        "ec2:GetLaunchTemplateData",
        "ec2:GetConsoleOutput",
        "ec2:GetConsoleScreenshot",
        "ec2:GetPasswordData",
        "cloudformation:GetTemplate",
        "cloudformation:DescribeStacks",
        "cloudfront:ListDistributions",
        "cloudfront:GetDistribution*",
        "route53:ListResourceRecordSets",
        "sns:ListSubscriptions*",
        "sns:GetSubscriptionAttributes",
        "sqs:ReceiveMessage",
        "logs:GetLogEvents",
        "logs:FilterLogEvents",
        # ADR-024 section 1.3 (template 2.3.0). The DC25 rows: each response carries a field
        # that can hold secrets or user data (docs/aws-map-permissions.md quotes it).
        "logs:StartQuery",
        "logs:GetQueryResults",
        "apprunner:DescribeService",
        "amplify:GetApp",
        "batch:DescribeJobDefinitions",
        "elasticbeanstalk:DescribeConfigurationSettings",
        "lightsail:GetContainerServiceDeployments",
        "eks:AccessKubernetesApi",
    }
)

OPERATION_ACTION: dict[tuple[str, str], str] = {
    ("ec2", "DescribeRegions"): "ec2:DescribeRegions",
    ("ec2", "DescribeAvailabilityZones"): "ec2:DescribeAvailabilityZones",
    ("ec2", "DescribeVpcs"): "ec2:DescribeVpcs",
    ("ec2", "DescribeSubnets"): "ec2:DescribeSubnets",
    ("ec2", "DescribeRouteTables"): "ec2:DescribeRouteTables",
    ("ec2", "DescribeInternetGateways"): "ec2:DescribeInternetGateways",
    ("ec2", "DescribeEgressOnlyInternetGateways"): "ec2:DescribeEgressOnlyInternetGateways",
    ("ec2", "DescribeNatGateways"): "ec2:DescribeNatGateways",
    ("ec2", "DescribeVpcEndpoints"): "ec2:DescribeVpcEndpoints",
    ("ec2", "DescribeVpcPeeringConnections"): "ec2:DescribeVpcPeeringConnections",
    ("ec2", "DescribeTransitGatewayAttachments"): "ec2:DescribeTransitGatewayAttachments",
    ("ec2", "DescribeSecurityGroups"): "ec2:DescribeSecurityGroups",
    ("ec2", "DescribeSecurityGroupRules"): "ec2:DescribeSecurityGroupRules",
    ("ec2", "DescribeNetworkInterfaces"): "ec2:DescribeNetworkInterfaces",
    ("ec2", "DescribeInstances"): "ec2:DescribeInstances",
    ("ec2", "DescribeVolumes"): "ec2:DescribeVolumes",
    ("ec2", "DescribeAddresses"): "ec2:DescribeAddresses",
    ("elbv2", "DescribeLoadBalancers"): "elasticloadbalancing:DescribeLoadBalancers",
    ("elbv2", "DescribeListeners"): "elasticloadbalancing:DescribeListeners",
    ("elbv2", "DescribeRules"): "elasticloadbalancing:DescribeRules",
    ("elbv2", "DescribeTargetGroups"): "elasticloadbalancing:DescribeTargetGroups",
    ("elbv2", "DescribeTargetHealth"): "elasticloadbalancing:DescribeTargetHealth",
    ("elbv2", "DescribeTags"): "elasticloadbalancing:DescribeTags",
    ("rds", "DescribeDBInstances"): "rds:DescribeDBInstances",
    ("rds", "DescribeDBClusters"): "rds:DescribeDBClusters",
    ("rds", "DescribeDBSubnetGroups"): "rds:DescribeDBSubnetGroups",
    ("rds", "ListTagsForResource"): "rds:ListTagsForResource",
    ("elasticache", "DescribeCacheClusters"): "elasticache:DescribeCacheClusters",
    ("elasticache", "DescribeReplicationGroups"): "elasticache:DescribeReplicationGroups",
    ("elasticache", "DescribeCacheSubnetGroups"): "elasticache:DescribeCacheSubnetGroups",
    ("elasticache", "DescribeServerlessCaches"): "elasticache:DescribeServerlessCaches",
    ("elasticache", "ListTagsForResource"): "elasticache:ListTagsForResource",
    ("ecs", "ListClusters"): "ecs:ListClusters",
    ("ecs", "DescribeClusters"): "ecs:DescribeClusters",
    ("ecs", "ListServices"): "ecs:ListServices",
    ("ecs", "DescribeServices"): "ecs:DescribeServices",
    ("eks", "ListClusters"): "eks:ListClusters",
    ("eks", "DescribeCluster"): "eks:DescribeCluster",
    ("eks", "ListNodegroups"): "eks:ListNodegroups",
    ("eks", "DescribeNodegroup"): "eks:DescribeNodegroup",
    ("lambda", "ListEventSourceMappings"): "lambda:ListEventSourceMappings",
    ("s3", "GetBucketTagging"): "s3:GetBucketTagging",
    ("s3", "GetBucketLocation"): "s3:GetBucketLocation",
    ("dynamodb", "ListTables"): "dynamodb:ListTables",
    ("dynamodb", "DescribeTable"): "dynamodb:DescribeTable",
    ("sqs", "ListQueues"): "sqs:ListQueues",
    ("sqs", "GetQueueAttributes"): "sqs:GetQueueAttributes",
    ("sns", "ListTopics"): "sns:ListTopics",
    ("route53", "ListHostedZones"): "route53:ListHostedZones",
    ("cloudformation", "ListStacks"): "cloudformation:ListStacks",
    ("cloudformation", "ListStackResources"): "cloudformation:ListStackResources",
    ("resource-explorer-2", "ListResources"): "resource-explorer-2:ListResources",
    ("resource-explorer-2", "Search"): "resource-explorer-2:Search",
    ("resource-explorer-2", "GetView"): "resource-explorer-2:GetView",
    ("resource-explorer-2", "ListViews"): "resource-explorer-2:ListViews",
    ("servicecatalog-appregistry", "ListApplications"): "servicecatalog:ListApplications",
    ("servicecatalog-appregistry", "GetApplication"): "servicecatalog:GetApplication",
    ("s3", "ListBuckets"): "s3:ListAllMyBuckets",
    ("resourcegroupstaggingapi", "GetResources"): "tag:GetResources",
    ("apigateway", "GetRestApis"): "apigateway:GET",
    ("apigateway", "GetVpcLinks"): "apigateway:GET",
    ("apigatewayv2", "GetApis"): "apigateway:GET",
    # ADR-024 section 1.2 (template 2.3.0): costmap.scaling only.
    ("autoscaling", "DescribeAutoScalingGroups"): "autoscaling:DescribeAutoScalingGroups",
    ("autoscaling", "DescribePolicies"): "autoscaling:DescribePolicies",
    ("autoscaling", "DescribeScheduledActions"): "autoscaling:DescribeScheduledActions",
    ("autoscaling", "DescribeWarmPool"): "autoscaling:DescribeWarmPool",
    ("autoscaling", "DescribeScalingActivities"): "autoscaling:DescribeScalingActivities",
    ("application-autoscaling", "DescribeScalableTargets"): (
        "application-autoscaling:DescribeScalableTargets"
    ),
    ("application-autoscaling", "DescribeScalingPolicies"): (
        "application-autoscaling:DescribeScalingPolicies"
    ),
    ("application-autoscaling", "DescribeScheduledActions"): (
        "application-autoscaling:DescribeScheduledActions"
    ),
    ("application-autoscaling", "GetPredictiveScalingForecast"): (
        "application-autoscaling:GetPredictiveScalingForecast"
    ),
    ("lambda", "GetFunctionScalingConfig"): "lambda:GetFunctionScalingConfig",
}

Role = Literal["map", "resource", "billing", "ours"]

# "ours": Cloudoptics' own broker identity, never a customer role (ADR-024 §3.2, plan X3, founder
# FQ9 = a). Public Price List reads and EC2 Spot price history only; infra/aws/bootstrap.py
# grants exactly these two actions to the broker (Sid PriceListReads). costmap/price_source.py
# is the only caller. The plan also listed pricing:DescribeServices and GetAttributeValues;
# nothing calls them, so they are not granted (least privilege; review #168 M6).
OURS_OPERATIONS: dict[tuple[str, str], str] = {
    ("pricing", "GetProducts"): "pricing:GetProducts",
    ("ec2", "DescribeSpotPriceHistory"): "ec2:DescribeSpotPriceHistory",
}

ROLE_OPERATIONS: dict[Role, dict[tuple[str, str], str]] = {
    "map": OPERATION_ACTION,
    # ListMetrics (S5b profile, ADR-024 §2.2): which instances publish CWAgent memory and which
    # services publish Container Insights, before asking for them. Already granted to the
    # resource role (resource-role.yaml, cloudoptics-access.yaml); no template change.
    "resource": {
        ("cloudwatch", "GetMetricData"): "cloudwatch:GetMetricData",
        ("cloudwatch", "ListMetrics"): "cloudwatch:ListMetrics",
        # Judge (c) (ADR-024 §8, plan Task 38): already allowed by ``compute-optimizer:Get*``
        # in the resource role's AwsNativeRecommendations statement (2.0.4 onwards, and the
        # access stack's resource role); no template change.
        ("compute-optimizer", "GetEnrollmentStatus"): "compute-optimizer:GetEnrollmentStatus",
        ("compute-optimizer", "GetEC2InstanceRecommendations"): (
            "compute-optimizer:GetEC2InstanceRecommendations"
        ),
        ("compute-optimizer", "GetAutoScalingGroupRecommendations"): (
            "compute-optimizer:GetAutoScalingGroupRecommendations"
        ),
        ("compute-optimizer", "GetECSServiceRecommendations"): (
            "compute-optimizer:GetECSServiceRecommendations"
        ),
        ("compute-optimizer", "GetLambdaFunctionRecommendations"): (
            "compute-optimizer:GetLambdaFunctionRecommendations"
        ),
    },
    "billing": {("bcm-data-exports", "GetExport"): "bcm-data-exports:GetExport"},
    "ours": OURS_OPERATIONS,
}
