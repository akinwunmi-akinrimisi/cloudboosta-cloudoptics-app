# ADR-024: Deployment-model recommendations on AWS: workload profile, deployment-option catalogue, cost models and break-even

**Status:** Proposed 15 Dec 2026. Parent: ADR-023 (application cost map on AWS, accepted 15 Dec 2026). This ADR specifies a new cost-map stage **S5b**, which runs after ADR-023's S5 (moves) and before S6 (architecture report) consumes its output. It does not change S1 to S5. Implements the "Proven moves" half of PRD v2 stage 5b (docs/15_prd_v2.md §5) for the question ADR-023 leaves open: *is this the right way to run this application, and what would it cost to run it another way?* The founder decisions already taken are under "Founder decisions recorded (15 Dec 2026)". Questions still open are in one place at the end ("Open questions for the founder").

## Context

ADR-023 gives every confirmed application:

- a provenance graph of its resources (`map_node`, `map_edge`);
- its cost per resource for the last 30 days (`map_cost`, from CUR 2.0 `EffectiveCost`);
- four answers (live, down-time, data sensitivity, busiest time);
- a fixed catalogue of twelve moves (M1–M12) that change a resource **inside** its current deployment model (gp2 to gp3, Graviton, NAT layout, Multi-AZ and so on);
- a deterministic planner, an evidence pack, and a narrative that the model may only write from that pack (ADR-023 §10).

What it does not answer is whether the deployment model itself fits the workload. A customer running a web API on an always-on Auto Scaling group that is idle 70% of the hours, a set of Lambda functions busy every second of the day, a three-node EKS cluster paying the extended-support fee for two services, or an App Runner service on a product AWS has closed to new customers, gets no advice today.

AWS has also changed the options under our feet in 2026. All of these are dated in the research files and confirmed by the judge unless noted:

- **Lambda now has several forms.** Event Functions (the classic function, renamed), Web Functions (Oct 2026, Node.js only, five Regions), MicroVMs (Jun 2026) and Lambda Managed Instances (EC2-backed, 15% management fee on CPU instance types).
- **The Lambda timeout is 30 minutes**, and 90 minutes for Lambda Managed Instances async and event-source-mapping invocations (quotas page). AWS's own "Fargate or Lambda?" decision guide, last updated 21 Aug 2026, still says 15 minutes; the quotas page wins.
- **App Runner is closed to new customers.** AWS recommends ECS Express Mode, which has no charge of its own.
- **New managed-capacity options.** ECS Managed Instances (14-day instance lifetime) and EKS Auto Mode (21-day node lifetime) each add a per-instance management fee that EC2 discounts do not reduce.
- **EKS fees.** Extended support costs $0.60 per cluster-hour against $0.10 for standard support, and it is on by default.
- **Aurora serverless scales to zero.** Minimum 0 ACU means auto-pause, with documented blockers such as RDS Proxy.
- **CloudFront flat-rate plans exist.** Only the Premium prices could be confirmed.

**Evidence base.** Three research files (compute options; scaling and traffic; data, front doors and static hosting) were compiled from official AWS pages on 15 Dec 2026. An independent judge then re-fetched 36 pages and checked 47 facts:

- 43 were confirmed, 0 were wrong and 4 were unsupported (rows 15, 24, 37 and 41: the App Runner closure date, the GetMetricData price on the pricing page, the CloudFront flat-rate Pro and Business prices, and Aurora DSQL prices and idle behaviour).
- **The judge's corrections are binding here.** Lambda timeouts follow the quotas page. "Up to X%" discount figures are never point estimates. The GetMetricData plan fits 100,800 datapoints per call and the 396,000 datapoints-per-second quota. Unsupported prices are never hard-coded. Every item on the judge's "dangerous to rely on" list becomes an explicit veto or confidence rule (§6.3).

Every number or limit below either traces to those files (source in the Sources section) or is marked **to verify** with a real-account test (T11 and up, continuing after ADR-023's T10) or a documentation check (DC1 and up). Numbers we chose ourselves, such as thresholds, sample counts and effort ranges, are labelled **design parameter** or **Cloudoptics estimate**, never presented as AWS facts.

**Constraints.**

- PRD v2 §9 rules out AI-written whole architectures, carrying out migrations, requiring traffic logs or tracing, and Kubernetes cost allocation beyond basic EKS visibility.
- ADR-023 Q2 (decided "no") forbids `lambda:ListFunctions`, `GetFunction` and `GetFunctionConfiguration`.
- EKS in-cluster scaling (HPA, Karpenter, Cluster Autoscaler) cannot be read through IAM: `eks:AccessKubernetesApi` is documented only as a console permission. EKS advice is therefore metrics-only.

---

## Decision summary

1. **New stage S5b: deployment-model recommendations**, advisory only (MAP AC8). It is fully deterministic. The model writes prose from the evidence pack under ADR-023 §10.4 and never chooses, ranks or prices anything.
2. **Template 2.2.0** adds six scaling-configuration read actions to the **resource** role. The founder approved them on 15 Dec 2026; `autoscaling:DescribeLaunchConfigurations` stays out because it returns user data. The resource role also gets its first explicit **Deny** statement, which lists exact action names only (§1).
3. **Workload profile.** Each compute workload of a confirmed application gets a profile read from CloudWatch `GetMetricData` in two tiers:
   - **H:** 1-hour periods for up to 365 days;
   - **F:** 1-minute periods for the last 14 days, demand series only.

   The query plan is packed so that no call exceeds 100,800 datapoints and none paginates. The customer's CloudWatch charge is computed from the Price List at run time and shown before the first run (§2).
4. **Deployment-option catalogue.** A versioned YAML file validated by Pydantic. Each entry declares its status, cost function over named usage drivers, idle cost, veto predicates, fit, operational burden, migration effort, sources and `verified_at`.
   - Rates are always resolved from the AWS Price List at run time. An option whose rates the Price List cannot supply is **"couldn't price"**: it is shown, but never recommended with a saving.
   - App Runner is catalogued as **closed to new customers**, with ECS Express Mode as the target (§3).
5. **Cost method** (§4):
   - Price the present deployment from the profile and check it against the bill (the gate).
   - Price alternatives over the same profile.
   - Draw break-even curves against a traffic multiplier, with the customer's actual traffic marked.
   - Express uncertainty as a seeded Monte Carlo (P10/P50/P90; same `facts_hash` gives the same plan).
   - Compute payback including migration effort.
   - Apply held commitments only where they carry over to the target.
6. **"Stay and tune" before re-platform.** Moves M13–M23 change scaling settings, capacity floors, purchase options, architecture or support tier inside the current model. Re-platform moves M24–M36 are judged against the tuned present, never the untuned one, so a saving is never counted twice (§5, §6).
7. **Hard-constraint vetoes.** Moves are vetoed by machine-checkable predicates with three-valued logic. A fact we couldn't check either blocks the move or caps its confidence, as each veto declares. Two new optional answers are added (Q-A5 "can any copy be replaced at any moment", Q-A6 "can users wait about a second after a quiet spell"); each is justified in §6.4.
8. **Daily drift check** with hysteresis. It tells the customer when an application has crossed a break-even line (§7).
9. **Outside judges** (§8):
   - (a) price-the-present within ±5% for at least 90% of judged applications;
   - (b) back-test, fitting on months 1–9 and pricing on months 10–12;
   - (c) Compute Optimizer cross-check with every disagreement explained;
   - (d) a property test proving that no recommendation violates a veto.

   Pass means (a) and (d) hold; (b) and (c) are reported as they come out.
10. **Ten PR-sized stages, S5b.1 to S5b.10** (§12).

## Founder decisions recorded (15 Dec 2026)

- **D1. New stage S5b** after S5 (moves): deployment-model recommendations. ADR-023 S1 continues unchanged.
- **D2. Template 2.2.0** adds to the **resource** role (`CloudopticsResourceReader`), not the map role:
  - `autoscaling:DescribeAutoScalingGroups`
  - `autoscaling:DescribePolicies`
  - `autoscaling:DescribeScheduledActions`
  - `autoscaling:DescribeWarmPool`
  - `application-autoscaling:DescribeScalableTargets`
  - `application-autoscaling:DescribeScalingPolicies`

  `autoscaling:DescribeLaunchConfigurations` stays excluded (user data).
- **D3. EKS in-cluster scaling** (HPA, Karpenter, Cluster Autoscaler) is not readable through IAM. EKS recommendations are metrics-only with lower confidence. "Kubernetes API read access" is raised as a future founder question (Q12) and is not designed in.

---

## 1. Permissions: template 2.2.0

### 1.1 Additions to the resource role

All of these have access level Read or List in the Service Authorization Reference. The "Returns" and "Secrets?" columns come from the research IAM table (scaling-and-traffic §A5), which the judge confirmed for the data-bearing rows.

| Action | Returns (what we keep) | Secrets or user data? | Status |
|---|---|---|---|
| `autoscaling:DescribeAutoScalingGroups` | Min, max and desired capacity, default cooldown, default instance warmup, health check, subnets, instances, launch template *reference*, mixed-instances policy (overrides, On-Demand base and percentage, Spot allocation strategy), capacity rebalance, warm pool configuration, traffic sources, tags. 100 per page. | No UserData field (API page and sample checked). Tags are free text and are kept under the ADR-023 tag rules. | Approved (D2) |
| `autoscaling:DescribePolicies` | Target tracking, step, simple and predictive policies: metric, target value, warmup, scale-in disabled, predictive mode and buffer | No | Approved (D2) |
| `autoscaling:DescribeScheduledActions` | Recurrence, time zone, min, max and desired per action | No | Approved (D2) |
| `autoscaling:DescribeWarmPool` | Pool state (Stopped, Running or Hibernated), min size, max prepared capacity, instances | No | Approved (D2) |
| `application-autoscaling:DescribeScalableTargets` | Min and max capacity for ECS services, DynamoDB tables and GSIs, Aurora replicas, Lambda provisioned concurrency | No | Approved (D2) |
| `application-autoscaling:DescribeScalingPolicies` | Target tracking (including ECS 20-second high-resolution metric types), step and predictive policies | No | Approved (D2) |
| `application-autoscaling:DescribeScheduledActions` | Scheduled scaling for ECS, DynamoDB, Aurora replicas and Lambda provisioned concurrency | No | **Q8, pending** |
| `application-autoscaling:GetPredictiveScalingForecast` | Hourly load and capacity forecast for ECS predictive scaling | No | **Q8, pending** |
| `lambda:GetFunctionScalingConfig` | `MinExecutionEnvironments` and `MaxExecutionEnvironments` for Lambda Managed Instances functions | No | **Q9, pending** |

**EC2 predictive forecasts need no new action.** They are read as CloudWatch metrics (`AWS/AutoScaling` `PredictiveScalingLoadForecast` and `PredictiveScalingCapacityForecast`, 1-hour resolution) through the existing `cloudwatch:GetMetricData`. That is why `autoscaling:GetPredictiveScalingForecast` is not requested.

**Already granted.** These are in the 2.0.4 resource role or the 2.1.0 map role, and S5b reuses them:

- `ec2:DescribeInstances` and `ec2:DescribeInstanceTypes` (instance type, platform, architecture, block devices);
- `rds:Describe*` (Aurora serverless capacity range, `DescribeDBProxies` and `DescribeDBProxyTargets` for the RDS Proxy veto, `DescribeGlobalClusters`);
- `elasticloadbalancing:Describe*` (load balancer attributes such as idle timeout);
- `eks:DescribeCluster` (Kubernetes version, for the extended-support move);
- `compute-optimizer:Get*` (judge (c));
- map role: `ecs:DescribeServices` (launch type, capacity provider strategy, desired count), `eks:DescribeNodegroup` (scaling config), `dynamodb:DescribeTable` (billing mode, provisioned throughput).

### 1.2 Never called: explicit Deny on the resource role

The resource role has had no Deny statement until now. 2.2.0 adds one. It lists **exact action names**, with no wildcards: `lambda:GetFunction*` would also deny `lambda:GetFunctionScalingConfig` if Q9 is approved, and the ADR-023 CI guard "no allowed action is matched by a deny pattern" would then fail.

| Action | Why it is never called | Source |
|---|---|---|
| `autoscaling:DescribeLaunchConfigurations` | `UserData`: "The user data to make available to the launched EC2 instances." Up to 16 KB, base64 | API_LaunchConfiguration.html (judge row 27) |
| `ec2:DescribeLaunchTemplateVersions` | `userData`: "The user data for the instance." | API_ResponseLaunchTemplateData.html (judge row 26) |
| `ec2:DescribeInstanceAttribute` | `Attribute=userData` is a valid value | API_DescribeInstanceAttribute.html |
| `ec2:GetLaunchTemplateData` | Launch-template-shaped data of an instance. User data is likely; the judge said to treat it as user-data-bearing | Judge §4 |
| `ecs:DescribeTaskDefinition` | Plaintext container `environment`. AWS: "We don't recommend that you use plaintext environment variables for sensitive information" | API_ContainerDefinition.html (judge row 28) |
| `lambda:GetFunction` | `Environment.Variables`, plus a code download link "valid for 10 minutes" | API_GetFunction.html (judge row 29) |
| `lambda:GetFunctionConfiguration`, `lambda:ListFunctions` | `Environment` variables. Forbidden by ADR-023 Q2 (decided "no"); used only if the founder ever reverses Q2 | API_FunctionConfiguration.html |
| `logs:GetLogEvents`, `logs:FilterLogEvents`, `logs:StartQuery`, `logs:GetQueryResults` | Any log content | SAR (research §A5) |
| `eks:AccessKubernetesApi` | Would expose Kubernetes objects. Not designed in (D3, Q12) | list_amazonelastickubernetesservice.html |

`apigateway` GET on stages (stage variables) and `cloudfront:GetDistribution` (origin custom headers) stay excluded under ADR-023 §1 and its map-role Deny.

### 1.3 Template, StackSet and CI

- **Versions.** `cloudoptics-access.yaml` moves to `templateVersion: "2.2.0"`. It includes 2.1.0 (map role), so a customer on 2.0.x who updates gets both. `resource-role.yaml` (StackSet member accounts) gets the same statements, so member accounts follow.
- **Statement layout.** The six approved actions go in a new statement `Sid: ScalingConfiguration`. The Q8 and Q9 actions are added only after approval, in the same statement.
- **CI guards.** `tests/test_cfn_map_role.py` is extended to the resource role and a new `tests/test_cfn_resource_role.py` is added. They check that:
  - the three template copies match;
  - no Allow is matched by any Deny;
  - every allowed action is in `docs/aws-map-permissions.md` with its Service Authorization Reference link;
  - the Deny contains every action in §1.2 and no wildcard.
- **Collector allow-list.** The botocore event-hook test from ADR-023 §12 covers the new collectors, so the code can only call operations in `docs/aws-map-permissions.md`.
- **Customer step.** Moving to 2.2.0 is one stack update, the same flow as 2.1.0 (ADR-023 §2, T1). Without it, scaling configuration is "couldn't check" and only the moves that need no scaling configuration run.

---

## 2. Workload profile

### 2.1 Unit of analysis

A **workload** is one compute component of a confirmed application, together with its front door and the data stores it uses. `costmap.build` derives workloads from the ADR-023 graph:

| Workload kind | Graph source | Front door (edge) | Notes |
|---|---|---|---|
| `asg` | `asg` group node and its instances | ALB/NLB target groups (`targets`) | Scaling configuration from §1.1 |
| `ec2_set` | Instances in the application that are not in an ASG | Target groups, or none | Single-instance sets are flagged |
| `ecs_service` | `ecs_service` | `loadBalancers` | Launch type or capacity provider: Fargate, Fargate Spot, EC2 or Managed Instances |
| `eks_cluster` | `eks_cluster` plus `eks_nodegroup` | Target groups pointing at node or pod IPs | Metrics-only (D3) |
| `lambda_fn` | Function ARN from the bill, tags, event source mappings and Resource Explorer (ADR-023 §2.3) | ALB Lambda target, API Gateway (bill), function URL (bill usage type, T17) | Memory size is derived from the bill (§2.6) |
| `apprunner_svc` | Bill only (`bill` provenance) | Built in | Status-driven move M31 |
| `static_site` | S3 bucket with internet egress on the bill, or an Amplify app on the bill | CloudFront (bill) | M32 |
| `db` | `rds_instance`, `rds_cluster`, `dynamodb_table`, `elasticache` | | Data-store options (§3.4) |

Shared resources (NAT, shared ALB, shared VPC endpoints) keep their ADR-023 allocated share. An alternative changes only the workload's own nodes; shared nodes are held at their current allocated cost unless a move removes the workload's use of them. That is stated in every comparison.

### 2.2 Metrics read

The metrics are read through the existing `cloudwatch:GetMetricData` on the resource role. Tier H is a 3,600-second period over up to 365 days (inside the 455-day 1-hour retention). Tier F is a 60-second period over the last 14 days (inside the 15-day 1-minute retention). Tier D is the daily drift top-up (§7). Each statistic is a separate `MetricDataQuery`.

| Component | Namespace | Metric | Dimensions | Statistics | Tiers | Feature |
|---|---|---|---|---|---|---|
| ALB | `AWS/ApplicationELB` | `RequestCount` | `LoadBalancer` | Sum | H, F, D | Demand series |
| ALB | `AWS/ApplicationELB` | `RequestCount` | `LoadBalancer`, `TargetGroup` | Sum | H, D | Split per workload (ADR-023 allocation) |
| ALB | `AWS/ApplicationELB` | `TargetResponseTime` | `LoadBalancer` (+`TargetGroup`) | Average, p95, p99, Maximum | H | Latency; Little's law |
| ALB | `AWS/ApplicationELB` | `ActiveConnectionCount` | `LoadBalancer` | Sum | H | Connection-lifetime estimate |
| ALB | `AWS/ApplicationELB` | `NewConnectionCount` (**to verify DC14**: not in the research metric list) | `LoadBalancer` | Sum | H | Connection-lifetime estimate |
| ALB | `AWS/ApplicationELB` | `ProcessedBytes` | `LoadBalancer` | Sum | H | Bytes per request (payload veto) |
| ALB | `AWS/ApplicationELB` | `ConsumedLCUs` | `LoadBalancer` | Sum | H | Present front-door cost |
| ALB | `AWS/ApplicationELB` | `HealthyHostCount` | `LoadBalancer`, `TargetGroup` | Average, Minimum | H | Capacity series fallback |
| NLB | `AWS/NetworkELB` | `ActiveFlowCount` / `NewFlowCount` / `ProcessedBytes` | `LoadBalancer` | Average and Max / Sum / Sum | H | Long-lived connection signal |
| API GW REST | `AWS/ApiGateway` | `Count`; `Latency`; `IntegrationLatency` | `ApiName`, `Stage` | Sum; Average, p99; p99, Maximum | H (`Count` also F, D) | Demand; timeout veto |
| API GW HTTP | **to verify DC14** (namespace not restated on the page) | `Count`, `IntegrationLatency` | `ApiId`, `Stage` | Sum; p99, Maximum | H (`Count` also F, D) | Demand; timeout veto |
| CloudFront | `AWS/CloudFront` (us-east-1, `Region=Global`) | `Requests`, `BytesDownloaded` | `DistributionId` (id from the bill or Resource Explorer; `ListDistributions` is forbidden) | Sum | H | Static-site and flat-rate allowance checks |
| EC2 (ASG) | `AWS/EC2` | `CPUUtilization` | `AutoScalingGroupName` | Average, Maximum | H; Average also F | Utilisation; burst |
| EC2 (standalone) | `AWS/EC2` | `CPUUtilization` | `InstanceId` | Average, Maximum | H | Utilisation |
| EC2 | `AWS/EC2` | `NetworkOut` | as above | Sum | H | Egress cross-check |
| EC2 T family | `AWS/EC2` | `CPUCreditBalance` (5-minute only) | as above | Minimum | H | Burstable fit |
| EC2 memory | `CWAgent` (only if `ListMetrics` finds it) | `mem_used_percent` | `InstanceId` or the ASG dimension the customer appended | Average, Maximum | H | Memory sizing; "couldn't check" when absent |
| ASG | `AWS/AutoScaling` | `GroupInServiceInstances`, `GroupDesiredCapacity` (group metrics must be enabled; free) | `AutoScalingGroupName` | Average, Maximum | H, D | Capacity series |
| ASG | `AWS/AutoScaling` | `PredictiveScalingLoadForecast`, `PredictiveScalingCapacityForecast` | `AutoScalingGroupName`, `PolicyName`, `PairIndex` | Average | H (only if a predictive policy exists) | Forecast versus actual |
| ECS | `AWS/ECS` | `CPUUtilization`, `MemoryUtilization` | `ClusterName`, `ServiceName` | Average, Maximum | H, D | Utilisation |
| ECS (if enabled) | `ECS/ContainerInsights` | `RunningTaskCount`, `CpuReserved`, `MemoryReserved` | `ClusterName`, `ServiceName` | Average, Maximum | H | Task count and size |
| Lambda | `AWS/Lambda` | `Invocations` | `FunctionName` (**to verify DC14**: dimension not stated on the pages fetched) | Sum | H, F, D | Demand series |
| Lambda | `AWS/Lambda` | `Duration` | `FunctionName` | Average, p99, Maximum, Sum | H | Duration; memory derivation |
| Lambda | `AWS/Lambda` | `ConcurrentExecutions` | `FunctionName` | Maximum | H, F | Concurrency |
| Lambda | `AWS/Lambda` | `Throttles`; `ProvisionedConcurrencyUtilization` (if provisioned concurrency is used) | `FunctionName` | Sum; Maximum | H | Quota pressure; M21 |
| SQS | `AWS/SQS` | `NumberOfMessagesSent` | `QueueName` | Sum | H, F, D | Async demand |
| SQS | `AWS/SQS` | `ApproximateNumberOfMessagesVisible`, `ApproximateAgeOfOldestMessage` | `QueueName` | Maximum | H | Backlog |
| RDS | `AWS/RDS` | `CPUUtilization`; `DatabaseConnections`; `FreeableMemory`; `ReadIOPS`, `WriteIOPS` | `DBInstanceIdentifier` | Average, Maximum; Minimum, Maximum; Minimum; Average | H | Sizing; auto-pause veto |
| Aurora | `AWS/RDS` | `ServerlessDatabaseCapacity`, `ACUUtilization` | `DBClusterIdentifier` (or `DBInstanceIdentifier`) | Average, Maximum | H | ACU series |
| DynamoDB | `AWS/DynamoDB` (as in ADR-023 §10.1; **DC14** because the page does not restate it) | `ConsumedReadCapacityUnits`, `ConsumedWriteCapacityUnits` | `TableName` | Sum | H, F | Capacity-mode moves |
| DynamoDB | as above | `ProvisionedReadCapacityUnits`, `ProvisionedWriteCapacityUnits`; `ThrottledRequests` | `TableName` | Average; Sum | H | Provisioned utilisation; throttling |

**Absent data is interpreted per metric.** An ALB with no requests does not report `RequestCount`, an inactive SQS queue does not report, and ECS reports only for running tasks: for these, absence means **zero**. For utilisation metrics, absence means **couldn't check** unless the resource was stopped (from the snapshot). Memory, per-task and per-pod metrics exist only if the customer installed the CloudWatch agent or enabled Container Insights. We never ask them to, because either would cost them money.

### 2.3 Query plan (fits the GetMetricData limits)

Limits, judge-confirmed:

- up to 500 metrics per call;
- `MaxDatapoints` default 100,800 per call;
- 500 requests per second per Region;
- **396,000 datapoints per second** for data older than 3 hours;
- 1-minute data kept 15 days, 5-minute 63 days, 1-hour 455 days.

| Tier | Period | Window | Datapoints per query | Queries per call (⌊100,800 / dp⌋, at most 500) |
|---|---|---|---|---|
| H | 3,600 s | min(365 d, resource age) | ≤ 8,760 | 11 |
| F | 60 s | 14 d | 20,160 | 5 |
| D | 3,600 s | last 48 h | 48 | 500 |

The 5-minute retention tier is not used. H covers the long view and F covers short bursts.

**Packing.**

- **Unit.** `costmap.profile` builds the full query list for one connection, account and Region.
- **Grouping.** Queries are grouped by tier, because one call has one `StartTime`, `EndTime` and period for all its queries (period can differ per query; we keep calls uniform for simplicity).
- **Packing rule.** Queries are packed first-fit so that Σ datapoints ≤ 100,800 and the count ≤ 500.
- **Invariant.** No call relies on `NextToken` pagination. A unit test asserts that `MaxDatapoints` is never exceeded for any generated plan. A real-account check, T12, confirms that a full call returns no `NextToken`.
- **Rate.** At most 3 calls per second per account and Region (3 × 100,800 = 302,400 datapoints per second, under the 396,000 quota). Whether that quota is per account or per account and Region is to verify (DC12); 3 calls per second is safe either way for one connection at a time. A token bucket per `AssumedSession` and Region enforces it (standards S6, S7), and SDK retries handle throttling (S5).

**Customer cost.** GetMetricData is charged per metric requested and is never free (the free-tier line excludes it; judge row 24).

- **The rate is read at run time** from the CloudWatch Price List offer (usage type pinned by T17). It is not hard-coded; the judge could not confirm it on the pricing page (row 24, DC2).
- **Per profile**, the cost is `metrics_requested × rate`, and it is stored on the profile row.
- **Example: a typical application.** One ALB with two target groups, one ASG, one RDS instance, one SQS queue and one Lambda function issue 39 queries on the first build:
  - ALB 14, ASG 5, RDS 7, SQS 4, Lambda 9;
  - 34 of them in H, which is 4 calls, and 5 in F, which is 1 call.
- **Example: a month.** After the first build, daily tier D re-reads 34 metrics and tier F is refreshed weekly. A month is about 1,100 metrics requested.
- **Order of magnitude.** At the rate the research read from the 11 Dec 2026 Price List file ($0.01 per 1,000 metrics, unconfirmed by the judge), that is about $0.011 per application per month. The product shows the run-time figure, not this one.
- **Where the customer sees it.** The opt-in dialog and the profile panel show the estimated monthly figure from the actual query plan.
- **ListMetrics.** It is used only to discover `CWAgent` and Container Insights metrics, once per weekly refresh, and is priced the same way.

### 2.4 Derived features

All features are computed in pure Python from the stored series (§9) and frozen into the evidence pack as facts `F-profile-<workload>-<feature>`. The demand series `r(t)` is the workload's front-door count; for a queue consumer it is SQS messages sent; for a Lambda function it is invocations. Time zone: the busiest-time answer's zone if given, else UTC.

| Feature | Definition | Window |
|---|---|---|
| `req_month` | Σ r over the last 30 complete days | H |
| `rate_p50_m`, `rate_p95_m`, `rate_p99_m`, `rate_max_m` | Percentiles of the per-minute rate | F |
| `rate_mean_h`, `rate_p99_h` | Mean and 99th percentile of the hourly rate | H, last 28 d |
| `peak_to_mean_h` | `rate_p99_h / rate_mean_h` | H, 28 d |
| `peak_to_mean_m` | `rate_max_m / mean(minute rate)` | F |
| `latency_avg_s`, `latency_p95_s`, `latency_p99_s`, `latency_max_s` | From `TargetResponseTime`, API Gateway `IntegrationLatency` or Lambda `Duration`. Hourly p95/p99 are combined across hours by taking the maximum (conservative) | H, 28 d |
| `latency_tail_ratio` | `latency_p99_s / latency_avg_s` | H, 28 d |
| `diurnal[24]` | Mean r by hour of day ÷ overall mean | H, 28 d |
| `weekly[168]` | Mean r by hour of week ÷ overall mean | H, 8 weeks (or what exists) |
| `diurnal_amplitude` | `(max diurnal − min diurnal)` | H |
| `weekend_ratio` | Mean weekend rate ÷ mean weekday rate | H |
| `zero_hour_share` | Share of hours with r = 0 | H, 28 d |
| `quiet_hour_share` | Share of hours with r < 5% of `rate_mean_h` (5% is a **design parameter**) | H, 28 d |
| `burst_cv_m` | Standard deviation ÷ mean of the per-minute rate | F |
| `ramp_5m_p99` | 99th percentile of `r(t+5 min) / r(t)` over minutes with r(t) ≥ the median | F |
| `concurrency_mean`, `concurrency_p99` | Little's law: concurrency ≈ arrival rate × duration (AWS Lambda docs: "Concurrency = (average requests per second) * (average request duration in seconds)"). Per hour: `(r_h / 3600) × latency_avg_s`. For Lambda, `ConcurrentExecutions` Maximum is read directly | H |
| `busy_share` | `concurrency_mean / concurrency_p99` (duty cycle against peak) | H, 28 d |
| `cpu_avg`, `cpu_p95`, `cpu_max` | Fleet CPU (ASG dimension or mean over instances) | H, 28 d |
| `headroom_p95` | `1 − cpu_p95 / 100` | H |
| `units_h` | Capacity in service per hour: `GroupInServiceInstances`, else `HealthyHostCount` average, else ECS `RunningTaskCount`, else snapshot desired count (confidence lowered) | H |
| `floor_util` | Demand-implied units at the 5th-percentile hour ÷ configured minimum capacity | H |
| `queue_age_max_s`, `queue_depth_p95` | From SQS | H |
| `bytes_per_req_avg` | `ProcessedBytes / RequestCount` | H |
| `conn_lifetime_est_s` | Little's law on connections: mean concurrent connections ÷ new connections per second. **To verify T16** (needs `NewConnectionCount`, DC14) | H |
| `trend_month_pct` | Least-squares slope of weekly totals over the last 12 weeks, as % per month | H |
| `history_days`, `coverage_share` | Days of data; share of expected datapoints present for metrics where absence is not zero | all |

**Static facts joined from the snapshot and Price List:**

- instance `vcpu` and `memory_gib` (Price List product attributes, T17);
- `platform` (Linux or Windows), `arch` (x86_64 or arm64) and `gpu_family` (instance family in the GPU or accelerator families);
- `nonroot_volumes` (EBS volumes attached beyond the root device), `single_instance`;
- ALB `idle_timeout_s` (load balancer attribute, default 60 s, range 1–4,000 s);
- `lb_scheme` (internet-facing or internal), `nlb_present`, `apigw_websocket_on_bill`;
- `region`, `eks_version`, `aurora_engine_version`, `rds_proxy_attached`, `global_cluster_member`.

### 2.5 Capacity calibration (instance- and task-based workloads)

Alternatives are sized from a per-workload calibration fitted on the last 28 days of tier H:

```
vcpu_seconds_used_h = cpu_avg_h/100 × units_h × vcpu_per_unit × 3600
vcpu_seconds_used_h ≈ a + b × r_h          (ordinary least squares)
```

- `b` is vCPU-seconds per request and `a` is the idle floor.
- R² and the standard error of `b` are stored. R² < 0.5 (**design parameter**) caps every re-platform move for that workload at confidence **low**.
- Memory sizing uses `mem_used_percent` when present; otherwise it is couldn't check, and memory-bound targets keep the present memory per unit.

### 2.6 Lambda functions without reading their configuration

ADR-023 Q2 forbids reading function configuration. So:

- **Memory size** is derived as `memory_gb ≈ billed Lambda GB-seconds (bill usage quantity) ÷ (Σ Duration Sum ÷ 1000)` over the same 30 days. **To verify T14** against the console on staging; until T14 passes, every Lambda-derived saving is capped at confidence **medium**.
- **Architecture** comes from the bill usage type (ADR-023 T5).
- **Provisioned concurrency** comes from the bill (usage type, T17), `ProvisionedConcurrencyUtilization`, and `DescribeScalableTargets` where it is autoscaled.
- **Runtime** is couldn't check. That matters for Web Functions (Node.js only) and SnapStart (Java 11+, Python 3.12+, .NET 8+).

### 2.7 EKS (metrics-only, D3)

- **What we read:** node-group EC2 CPU (by instance, or by the node group's ASG dimension), node counts from `eks:DescribeNodegroup` scaling config, the cluster fee and extended-support usage on the bill (T19), and `ContainerInsights` pod metrics only if already enabled.
- **What we can't read:** HPA targets, Karpenter NodePools and Cluster Autoscaler settings are couldn't check.
- **Consequences:** EKS moves are capped at confidence **medium**. Moves that would need pod-level facts (EKS on Fargate, Auto Mode fit) are listed but not recommended in v1.

---

## 3. Deployment-option catalogue

### 3.1 Files and schema

- **Location:** `apps/api/src/cloudoptics/costmap/options/*.yaml`, one file per option, loaded by `costmap/options/schema.py` (Pydantic v2, `extra="forbid"`).
- **Versioning:** the catalogue has a version string, `options_version`, bumped on any change and stored on every report next to ADR-023's `catalogue_version`.
- **Interpreter:** predicates and cost terms use one small expression language, parsed by a whitelisted AST evaluator. It allows comparisons, `and`/`or`/`not`, `in`, `min`/`max`/`ceil`, arithmetic, numeric literals, and fact references such as `profile.latency_max_s` or `node.platform`. It has no calls, no attribute access beyond declared facts, and no I/O.
- **Unknowns:** evaluation is three-valued (Kleene). A fact that is "couldn't check" yields `unknown`.

```yaml
id: ecs_fargate
title: Amazon ECS on AWS Fargate
family: compute            # compute | front_door | static | data | async | component
status: open               # open | no_new_features | closed_to_new_customers
existing_customers: null   # for closed options: what existing users may still do
variants: [x86_64, arm64]  # priced separately
drivers:                   # named usage drivers; quantities come from driver mappers (§4.2)
  - {name: vcpu_seconds, unit: vCPU-s}
  - {name: mem_gb_seconds, unit: GB-s}
  - {name: eph_storage_gb_seconds_over_20, unit: GB-s}
cost:                      # Σ quantity × price(price_ref) × factor
  - {driver: vcpu_seconds, price_ref: {service: AmazonECS, filters: {usagetype_suffix: Fargate-vCPU-Hours:perCPU, arch: $variant}, unit_convert: per_hour_to_per_second}, factor: 1}
  - {driver: mem_gb_seconds, price_ref: {service: AmazonECS, filters: {usagetype_suffix: Fargate-GB-Hours, arch: $variant}, unit_convert: per_hour_to_per_second}, factor: 1}
  - {driver: eph_storage_gb_seconds_over_20, price_ref: {service: AmazonECS, filters: {usagetype_suffix: Fargate-EphemeralStorage-GB-Hours}, unit_convert: per_hour_to_per_second}, factor: 1}
billing_rules:
  - {rule: per_second_min_60s, source: fargate_pricing}       # "per second with a 1-minute minimum"
idle_cost: {kind: computed, note: "min tasks × task size × hours; zero only when the service scales to 0 tasks"}
discounts: {commitment_portability: [compute_savings_plan], fees_discountable: null}
limits:                    # veto predicates (§6.3); ids are global
  - {veto: V-GPU, when: "node.gpu_family", on_unknown: block}
  - {veto: V-FARGATE-SIZE, when: "workload.unit_vcpu > 32 or workload.unit_memory_gib > 244", on_unknown: caveat}
  - {veto: V-WINDOWS-ARM, when: "node.platform == 'windows' and variant == 'arm64'", on_unknown: block}
  - {veto: V-LOCAL-STATE, when: "node.nonroot_volumes > 0 or answers.replaceable == 'no'", on_unknown: caveat}
fits:
  - {text: "Fargate is ideal for long-running applications, microservices, or batch processing.", source: fargate_or_lambda}
not_fits:
  - {text: "GPU workloads (gpu is not valid in Fargate tasks)", source: fargate_task_defs}
ops_burden: {level: low, reason: "No instances to patch or scale; task sizes fixed per task definition"}
migration:                 # Cloudoptics estimates, engineer-days [min, mode, max]; §3.5
  - {from: asg, effort_days: [5, 10, 20], dual_run_days: [2, 7], basis: estimate}
  - {from: ecs_ec2, effort_days: [1, 2, 5], dual_run_days: [1, 3], basis: estimate}
  - {from: lambda_event, effort_days: [3, 5, 10], dual_run_days: [2, 7], basis: estimate}
required_facts: [profile.rate_mean_h, profile.busy_share, calib.b, node.platform, node.gpu_family]
confidence_rules:
  - {cap: low, when: "calib.r2 < 0.5"}
  - {cap: medium, when: "workload.task_size_source == 'derived'"}
regions: {rule: price_list_presence}
sources:
  - {key: fargate_pricing, url: "https://aws.amazon.com/fargate/pricing/", retrieved: 2026-12-15, quote: "Pricing is calculated per second with a 1-minute minimum."}
  - {key: fargate_task_defs, url: "https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html", retrieved: 2026-12-15, quote: "32768 (32 vCPU) | 60 GB, 120 GB, 244 GB | Linux"}
  - {key: fargate_or_lambda, url: "https://docs.aws.amazon.com/decision-guides/latest/decision-guides/fargate-or-lambda.html", retrieved: 2026-12-15, quote: "Fargate is ideal for long-running applications, microservices, or batch processing."}
verified_at: 2026-12-15
```

`usagetype_suffix` values and filter keys above are illustrative. The exact Price List service codes, attribute names and values are pinned by T17 through `GetAttributeValues` (as ADR-023 T7 did for NAT and gp2/gp3).

**Pydantic rules (validated at load and in CI):**

- `status` is in the enum, and a `closed_to_new_customers` option must name `existing_customers` and `successor`.
- **Every `cost` term has a `price_ref` or is explicitly `unpriced: <reason>`.**
  - There is **no numeric price field anywhere in the schema**.
  - A `factor` other than 1 is allowed only if the same number appears, as a percentage or ratio, in the quote of one of the entry's sources. Lambda Managed Instances' 0.15 is checked against "15% for CPU instance types".
  - Discount percentages ("up to 66%", "up to 70%", "up to 90%") may appear only in `claims` (free text shown as AWS's own words). The formula grammar cannot reference `claims`.
- Every `limits[].veto` exists in the global veto table (`vetoes.yaml`, §6.3) and declares `on_unknown`.
- Every fact referenced by a predicate or driver mapper is declared in `facts.yaml` (the ADR-023 §10.2 check, extended).
- `sources` is non-empty; each has a URL, a retrieval date and a quote of at most 25 words; each URL is in the Sources section of this ADR or a successor.
- `verified_at` is no more than 120 days before the CI run date (§3.6).

### 3.2 Pricing at run time

- **Resolver.** `costmap/options/prices.py` resolves each `price_ref` for the workload's Region through the Price List Query API from **our** account (`pricing:GetProducts`, filters confirmed with `GetAttributeValues`; ADR-023 §10.1).
- **Caching.** Results are cached in `price_catalog` by `(service, region, sku, version)`, with `publicationDate` and `effectiveDate` stored as the report's price date.
- **Tiers.** Tiered prices (Lambda duration, API Gateway requests) are applied at the **account's** position in the tier for the current month, from the bill's usage. AWS tiers Lambda "per architecture, region, and account".
- **Unresolved references.** A `price_ref` that resolves to zero or several SKUs makes the option **couldn't price** for that Region. It is shown in the comparison with the reason and is never given a saving.
- **Free tiers** are excluded on both sides of every comparison. How free-tier usage shows in FOCUS `ListCost` is to verify (T13).
- **Region availability.** An option is available in a Region if every `price_ref` resolves there, combined with the entry's explicit Region list where AWS publishes one (Web Functions, MicroVMs, SnapStart exclusions).
- **Spot prices** are not in the Price List. EC2 Spot prices are read from **our** account with `ec2:DescribeSpotPriceHistory`, mapped by Availability Zone **ID** rather than name (to verify T24), so the customer role needs no new permission. A Fargate Spot price source is to verify (DC15). Until it is confirmed, Fargate Spot is couldn't price.

### 3.3 v1 entries

"Idle" means the monthly cost at zero traffic. "Drivers" are the usage drivers the cost function is written over; every rate comes from the Price List. Sources are listed per entry in the YAML; the key ones are cited here.

**Compute**

| id | Status | Drivers | Idle cost | Key limits (veto ids) | Notes and sources |
|---|---|---|---|---|---|
| `ec2_on_demand` | open | instance-hours by type and OS, EBS GB-month, public IPv4 hours | Instance-hours × floor capacity | V-WINDOWS (for targets), V-REGION | Per second with a 60 s minimum; SLES hourly (EC2 on-demand page) |
| `ec2_spot` (purchase variant) | open | Spot instance-hours by type and AZ (our-account price history) | As on-demand floor | V-SPOT | Two-minute interruption notice. "Save up-to 90%" is a claim, never a rate |
| `ec2_burstable_t` | open | instance-hours + surplus credits (vCPU-hours) | Instance-hours | V-T-SUSTAINED (cpu_p95 above baseline) | Unlimited-mode surplus credits; credit rate from the Price List (the research's $0.05/vCPU-h is [ext], to verify DC16) |
| `ecs_ec2` | open | EC2 drivers (no ECS charge) | EC2 floor | as EC2 | "There is no additional charge for Amazon ECS orchestration." |
| `ecs_fargate` | open | vCPU-s, GB-s, ephemeral GB-s over 20 GB (x86 or Arm) | Min tasks × size × hours | V-GPU, V-FARGATE-SIZE, V-WINDOWS-ARM | Per second, 1-minute minimum (Windows 5-minute); up to 32 vCPU / 244 GB; no GPU, no privileged mode, awsvpc only |
| `ecs_fargate_spot` | open | as Fargate at the Spot rate | as Fargate | V-SPOT, V-WINDOWS | Linux only; two-minute warning; not on EKS. Couldn't price until DC15 |
| `ecs_managed_instances` | open | EC2 instance-hours + per-instance management fee by type | Instance floor + fee | V-WINDOWS, V-MI-14D, V-CUSTOM-AMI | Fee "applies regardless of your EC2 purchase option"; 14-day drain; Bottlerocket only, no SSH; Compute and Instance Savings Plans apply to the EC2 part |
| `ecs_express_mode` | open | Fargate drivers + share of ALB (ALB shared across Express services with the same networking) | Fargate floor + ALB share | as Fargate + V-NON-HTTP | "There is no additional charge for using an Amazon ECS Express Mode service." AWS-recommended App Runner successor |
| `eks_control_plane` (component) | open | cluster-hours at the standard or extended rate | Cluster-hours (about $73/month at the standard rate; arithmetic from $0.10/h) | n/a | Standard $0.10 and extended $0.60 per cluster-hour; extended support on by default |
| `eks_ec2_nodes` (managed node groups and Karpenter) | open | EC2 drivers + control plane | Control plane + node floor | as EC2 | "no additional costs to use Amazon EKS managed node groups" |
| `eks_fargate` | open | Fargate drivers + control plane | Control plane | V-GPU, V-DAEMONSET, V-WINDOWS, V-ARM-EKS-FARGATE | No EBS, private subnets only, no Fargate Spot. Listed, not a v1 target (pod facts couldn't be checked, §2.7) |
| `eks_auto_mode` | open | EC2 + per-instance Auto Mode fee + control plane | Control plane + node floor + fee | V-AUTO-21D, V-CUSTOM-AMI | Fee "independent of the EC2 instance purchase option"; 21-day node lifetime. Listed, not a v1 target |
| `lambda_event` | open | requests, GB-s by architecture, ephemeral GB-s over 512 MB, provisioned-concurrency GB-s (variant), streamed GB (variant) | **$0** (no provisioned concurrency) | V-LAMBDA-TIMEOUT (1,800 s), V-PAYLOAD, V-LONG-CONN, V-GPU, V-WINDOWS, V-LAMBDA-MEM (10,240 MB), V-COLD-START | Billed per 1 ms, including init. "Concurrency = (average requests per second) * (average request duration in seconds)" |
| `lambda_managed_instances` | open | EC2 instance-hours + fee factor 0.15 (CPU) or 0.0975 (GPU G-series) × EC2 on-demand price + requests | **≥ 3 instances by default**; scale-to-zero billing **unknown** (DC7) | V-LAMBDA-TIMEOUT (sync 1,800 s; async/ESM 5,400 s), V-THREAD-SAFETY (caveat) | "EC2 pricing discounts only apply to the underlying EC2 compute, not to the management fee." The $160.36 worked example is not used (no instance type or Region) |
| `lambda_web_functions` | open | requests ($0.30/M on the pricing page), active vCPU-s, memory GB-s for environment lifetime | **unknown** (memory billed while environments live; no minimum stated) | V-RUNTIME-NODE (runtime couldn't check → block), V-REGION (5 Regions), V-WEBFN-LIMITS (2 vCPU, 2 GB, timeout ≤ 900 s, init 10 s), V-PRIVATE (no PrivateLink) | **Couldn't price** in v1: idle term unknown, Price List presence to verify (T17). Listed with reasons |
| `lambda_microvms` | open | baseline compute while running, snapshot and image storage | Baseline while running | 8-hour maximum | Purpose-built for isolated sandboxes; **never a target** for ordinary workloads |
| `lightsail` (instances, containers) | open | flat bundles (Price List presence to verify, T17) | Bundle price | n/a | Listed; no v1 move |
| `batch`, `beanstalk` | open | underlying compute (no charge of their own) | Underlying | as underlying | "There is no additional charge for AWS Batch." / "… for AWS Elastic Beanstalk." Wrappers, not targets |
| `app_runner` | **closed_to_new_customers**; existing customers: can keep running and create new services, **no new features** | not catalogued (closed) | n/a | n/a | "we do not plan to introduce new features." Successor `ecs_express_mode`. Closure date on the product page (30 Apr 2026) is unconfirmed (judge row 15, DC1) |
| `step_functions` (component) | open | not a host | n/a | n/a | Orchestration glue only; never a target |

**Operational burden** (`ops_burden.level`, a Cloudoptics assessment from what each option leaves the customer to run, not an AWS rating):

- **Low:** Fargate, Express Mode, Lambda Event Functions, Web Functions.
- **Medium:** ECS Managed Instances, EKS Auto Mode, Lambda Managed Instances (capacity providers, thread safety), EC2 in an ASG, Lightsail, Beanstalk.
- **High:** ECS on self-managed EC2, EKS with managed node groups or Karpenter, EKS on Fargate. Each of these needs cluster or AMI upkeep, and Kubernetes version upgrades for EKS.

**Front doors**

| id | Status | Drivers | Idle cost | Key limits | Notes |
|---|---|---|---|---|---|
| `alb` | open | ALB-hours, LCU-hours (max of four dimensions per hour), public IPv4 per AZ | Hourly fee + IPv4 addresses (never zero) | 100 rules, 100 target groups, 1,000 targets; Lambda target 1 MB request/response and no WebSockets (judge row 31); idle timeout default 60 s (1–4,000 s) | Present cost from `ConsumedLCUs` and the bill. LCU dimension thresholds for a **new** ALB are to verify (DC17, judge row 30) |
| `nlb` | open | NLB-hours, NLCU-hours, IPv4 | Hourly + IPv4 | TCP idle 350 s default | L4; long-lived connections |
| `apigw_rest` | open | requests (tiered), cache-hours (optional) | $0 (cache-hours if enabled) | Integration timeout 50 ms–29 s; payload 10 MB; idle 310 s | |
| `apigw_http` | open | requests (tiered, 512 KB metering increments: digest, DC18) | $0 | "Maximum integration timeout 30 seconds", not raisable; payload 10 MB | No caching, usage plans or API keys |
| `apigw_websocket` | open | messages (32 KB increments), connection-minutes | $0 | Idle and maximum duration to verify (DC18) | Listed |
| `lambda_function_url` | open | none of its own | $0 | AWS_IAM or NONE only; public only (no PrivateLink); max RPS = 10 × reserved concurrency | "There are no additional charges for the URL endpoint itself." |
| `cloudfront_payg` | open | GB out by region class, requests per 10,000 | $0 | n/a | Always free: 1 TB out and 10,000,000 requests per month; origin fetch from AWS origins free |
| `cloudfront_flat_rate` | open | plan fee | Plan fee | V-FLATRATE-FEATURES (couldn't check: config not read → block), allowance check (Requests and BytesDownloaded per month ≤ plan allowance) | Allowances and Premium ladder confirmed (row 36). **Pro and Business prices unconfirmed (row 37, DC3)** → couldn't price except Premium. "Traffic delivery might be adjusted" under sustained overuse. Listed, never recommended in v1 |

**Static hosting**

| id | Status | Drivers | Idle cost | Notes |
|---|---|---|---|---|
| `s3_cloudfront` | open | S3 GB-month, GET/PUT requests, CloudFront drivers | Storage only | Data from S3 to CloudFront is not charged |
| `amplify_hosting` | open | **unpriced** (judge contradiction 8: pay-as-you-go page and plan-tier page disagree) | unknown | Present cost from the bill only; never a target |
| `lightsail_object_cdn` | open | bundles (T17) | Bundle | Listed |

**Data and async**

| id | Status | Drivers | Idle cost | Key limits | Notes |
|---|---|---|---|---|---|
| `rds_instance` (Single-AZ, Multi-AZ) | open | instance-hours by class and deployment option, storage GB-month, provisioned IOPS | Instance-hours 24×7 + storage | n/a | Multi-AZ priced from the Price List `deploymentOption` (ADR-023 M12) |
| `aurora_provisioned` (Standard, I/O-Optimized) | open | instance-hours, storage GB-month, I/Os (Standard only) | Instance-hours + storage | n/a | AWS: I/O-Optimized pays off when I/O is above 25% of Aurora spend |
| `aurora_serverless` (min 0 or min ≥ 0.5) | open | ACU-hours (Standard or I/O-Optimized), storage, I/Os | min 0 with no connections: storage only; min 0.5: 0.5 ACU × hours + storage | V-AURORA-PAUSE (min 0 only), V-AURORA-ENGINE | Resume about 15 s, 30 s+ after 24 h paused. AWS positions auto-pause for dev/test or systems without a stringent SLO (judge §4). Min 0.5 is **not** scale to zero |
| `aurora_dsql` | open | **unpriced** (row 41, DC4) | unknown (idle claim unconfirmed) | 5-minute transaction timeout; ≤ 10 MB modified per transaction | Listed; never a target in v1 |
| `rds_proxy` (component) | open | vCPU-hours or ACU-hours of targets | per target | Blocks Aurora auto-pause | Detected, never proposed |
| `dynamodb_on_demand` | open | read request units, write request units, storage | Storage only | n/a | |
| `dynamodb_provisioned` | open | RCU-hours, WCU-hours (with autoscaling simulation), storage | Provisioned floor + storage | V-DDB-SWITCH (switch frequency limit to verify, DC19) | AWS default autoscaling target 70% (digest, DC19). Reserved capacity: "up to" figures are claims only |
| `elasticache_serverless` / `elasticache_nodes` / `memorydb` | open | GB-hours + ECPU / node-hours | Valkey minimum 100 MB stored; others 1 GB / nodes 24×7 | n/a | Listed; no v1 move (no metric source for ECPU demand, DC20) |
| `sqs`, `sns`, `eventbridge` | open | requests (64 KB chunks) / events | $0 | n/a | Listed as async patterns. Used in vetoes (queue-driven) and fits, not as moves in v1 |

**Components priced inside alternatives (ADR-023 §5 shares):**

- NAT gateway (hourly + GB processed);
- interface and gateway endpoints;
- public IPv4 ($0.005 per hour, in use or idle, confirmed; still read from the Price List);
- cross-AZ transfer (Price List, DC21).

### 3.4 Status rules

- The planner never proposes a move **to** an option whose status is not `open`.
- An application already on a `closed_to_new_customers` or `no_new_features` option gets the status-driven move to its `successor` (M31). The move is shown even if it costs more, with the cost difference stated. It is never `safe_without_answers`.
- A status change is a catalogue PR. The quarterly re-verification (§3.6) re-reads each status page.

### 3.5 Migration effort (Cloudoptics estimates)

AWS publishes no effort figures. `migration[].effort_days` are **Cloudoptics v1 estimates** in engineer-days (min, mode, max), used as a triangular distribution in the Monte Carlo (§4.7). They are shown to the customer as "our estimate" and calibrated by **C1**: design partners report actual days for any move they carry out, and the ranges are revised each quarter. `dual_run_days` is the overlap during which both deployments are paid for. App Runner to Express Mode uses AWS's guide (keep App Runner "24-48 h for rollback").

| From → to | Effort (min, mode, max) | Dual run (days) |
|---|---|---|
| Scaling-setting moves (M13–M18, M20, M21) | 0.25, 0.5, 2 | 0 |
| Graviton (M19) | 1, 3, 10 | 1, 3 |
| EKS standard-support upgrade (M22) | 1, 3, 10 | 0 |
| Aurora Standard ↔ I/O-Optimized (M23) | 0.25, 0.5, 1 | 0 |
| ASG or EC2 → ECS on Fargate / Express Mode (M24) | 5, 10, 20 | 2, 7 |
| ASG, EC2 or ECS → Lambda (M25) | 10, 15, 30 | 3, 14 |
| Lambda → ECS on Fargate / Express Mode (M26) | 3, 5, 10 | 2, 7 |
| Lambda → Lambda Managed Instances (M27) | 1, 2, 4 | 1, 3 |
| ECS Fargate → ECS Managed Instances (M28) | 1, 2, 3 | 1, 2 |
| ECS on EC2 or MI → Fargate (M29) | 1, 2, 5 | 1, 3 |
| EKS → ECS (M30) | 10, 20, 40 | 7, 14 |
| App Runner → Express Mode (M31) | 2, 3, 5 | 1, 2 (AWS guide) |
| S3 or Amplify static → S3 + CloudFront (M32) | 0.5, 1, 3 | 1, 3 |
| Aurora provisioned ↔ serverless (M33, M34) | 0.5, 1, 3 | 0, 1 |
| DynamoDB capacity mode (M35, M36) | 0.25, 0.5, 1 | 0 |

### 3.6 Freshness: CI check and quarterly re-verification

- **CI** (`tests/test_options_catalogue.py`, every PR). Every entry has at least one source with URL, retrieval date and quote, and `verified_at ≥ today − 120 days`. A stale entry fails the build with the entry id and the oldest source. The same check runs on a schedule (`catalogue.freshness`, daily), so the build cannot go stale unnoticed between PRs.
- **Weekly price check** (`catalogue.verify_prices`, our account). Every `price_ref` in every open option is resolved for us-east-1 and the customer Regions in use. A reference that stops resolving opens a GitHub issue labelled `catalogue`, and the option turns **couldn't price** until it is fixed.
- **Quarterly re-verification** (first week of January, April, July and October; tracked as a recurring task in the release checklist). For every entry the owner:
  - re-reads each source page;
  - re-checks status (open, no new features, closed);
  - re-checks hard limits against the quotas pages;
  - re-checks Region lists;
  - re-runs the DC checks still open;
  - bumps `verified_at` and `options_version`.

  The PR body lists what changed. A limit change updates `vetoes.yaml` in the same PR.

---

## 4. Cost models and the decision method

### 4.1 Pipeline

```
profile (F-profile-…) + snapshot + bill + answers
   → driver mappers (per option family)            § 4.2
   → Price List prices (F-price-…)                 § 3.2
   → modeled monthly cost, list basis              § 4.2
   → discounts that carry over (effective basis)   § 4.6
   → Monte Carlo over the profile (P10/P50/P90)    § 4.7
   → break-even, payback, vetoes, ranking          § 4.5, 4.8, 6.3, 4.9
```

All of it lives in `costmap/deploy/` as pure Python with no I/O, called from the ADR-023 planner as `plan(facts, catalogue, options) -> Plan`. Same inputs give the same plan byte for byte. `facts_hash` now covers the profile, the options version, the Price List versions and the answers.

### 4.2 Driver mappers

Each mapper turns the hourly profile into driver quantities for one month (the last 30 complete days, so the comparison matches the bill window).

- **Instance- and task-based options** (EC2, ECS on EC2, ECS Managed Instances, Fargate, Express Mode, LMI, EKS nodes). A capacity simulator, run hourly:

  ```
  need_vcpu_h  = a + b × r_h                                 (§2.5)
  units_h      = max(floor_units, ceil(need_vcpu_h / (vcpu_per_unit × target_util × 3600)))
  floor_units  = max(option minimum, 2 if live and downtime ∈ {minutes, hours} else 1)
  ```

  - **Two-AZ floor.** The rule of two units for live, low-tolerance applications follows REL10-BP01 ("Deploy and operate all production workloads in at least two Availability Zones").
  - **Target utilisation.** `target_util` is the present target-tracking target if one exists, otherwise 0.5 (**design parameter**).
  - **Unit size.** The smallest catalogue size with `memory_gib ≥ present memory per unit × mem_used_p95 / 100` (present memory if couldn't check) and `vcpu ≥ 0.25`.
  - **Option minimums.** LMI uses 3 instances (AWS default for AZ resilience). Fargate tasks are billed per second, with a 1-minute minimum per task start.
  - **Bin-packing.** For MI and ECS on EC2, tasks are packed first-fit-decreasing on (vCPU, memory) over the candidate families priced in the Region.
- **Lambda (Event Functions)**, per hour:
  - `requests_h = r_h`;
  - `gb_seconds_h = r_h × max(b × 1.769, latency_avg_s × mem_gb)`.

  `1.769` GB-s per vCPU-s comes from "1,769 MB = 1 vCPU" (quotas page). The first term covers CPU-bound work; the second covers I/O-bound work at the chosen memory. `mem_gb` is sampled from {0.5, 1, 2} GB in the Monte Carlo (**design parameter**). For an existing function, `mem_gb` is the derived memory (§2.6).
  - **Provisioned concurrency** is added when Q-A6 = "no" or unanswered for a live application: `pc_gb_seconds = ceil(concurrency_p50 in busiest hours) × mem_gb × seconds in busiest hours`.
- **Lambda Managed Instances.** EC2 instances from the capacity simulator with floor 3. The fee is `0.15 × on-demand price × instance-hours`. Requests are added at the request price. The per-request duration charge does not apply. Concurrency per instance needs thread safety: a V-THREAD-SAFETY caveat.
- **Front doors:**
  - **ALB:** hours × hourly price + LCU-hours. For an existing ALB, LCU-hours come from `ConsumedLCUs`. For a new ALB they come from the four dimensions (DC17).
  - **API Gateway:** requests × tiered price.
  - **Function URL:** $0.
  - **CloudFront PAYG:** bytes and requests above the always-free allowance, at the account level.
- **Aurora serverless:**
  - **From provisioned:** `ACU_h = max(min_acu, instance_acu_equiv × cpu_avg_h / 100)` with `instance_acu_equiv = memory_gib / 2`. The 2 GiB-per-ACU equivalence is **to verify (DC8)**; until then, confidence is capped at low.
  - **From serverless:** `ServerlessDatabaseCapacity` hourly is used directly.
  - **Min 0:** hours with `DatabaseConnections` Maximum = 0 for longer than the idle timeout count as paused (compute 0).
- **DynamoDB:**
  - **On-demand:** consumed RCU and WCU × request-unit price. Whether 1 consumed unit equals 1 request unit for every item size is to verify (DC9).
  - **Provisioned:** the hourly provisioned level is simulated as `ceil(max over the hour of per-second consumed (from tier F) / 0.7)`, held for the hour, and priced per RCU-hour and WCU-hour. Outside tier F's 14 days, the hourly Maximum is used (whether Maximum at 1 h is the largest 1-minute value is DC9).
- **Static (S3 + CloudFront):** present S3 data-transfer-out (bill, bucket resource id) and request lines become CloudFront GB out and requests above the free allowance, plus S3 GET requests for cache misses. The cache-hit share is unknown and sampled in [0.5, 0.95] (**design parameter**); `CacheHitRate` exists only as a paid additional metric.

### 4.3 Price the present (the gate)

For each workload, the present deployment is modeled with its own mapper over the same 30 days, at list prices. Two numbers are compared:

1. **The price check (unit test of the price mapping).** Σ (bill `usage_quantity` per usage type × Price List rate) against the bill's list cost for the same lines. This needs FOCUS `ListCost` on `cost_resource_daily`: S5b.1 adds `list_cost_usd`, which ingestion already computes (`aggregate.py`). A mismatch above 1% means a Price List mapping bug and fails the run for that workload.
2. **The model check (judge (a)).** The profile-driven modeled list cost of the application's modeled workloads against the billed `list_cost_usd` of the same nodes in `map_cost`. It must be within ±5%.

**Coverage rule.** An application is judged only if workloads with a mapper cover at least 80% of its billed cost (**design parameter**). Otherwise it is "not judged" and the share is reported.

**Gate.**

- **Fail.** If the model check fails, re-platform moves are suppressed for that application, and the report says in plain words: "Our model of how this app runs today is X% off its bill, so we don't compare other ways to run it yet." Stay-and-tune moves whose saving is computed from the bill (M19, M21, M22, M23) still appear.
- **Pass.** The model's error ε is carried into the Monte Carlo as a multiplicative noise term on every modeled cost, uniform in [−|ε|, +|ε|].

### 4.4 Price alternatives

Each candidate option that the move detectors (§5, §6) surface is priced with its mapper over the **same** 30-day profile and Region, list basis first.

- **Against the tuned present.** If stay-and-tune moves are kept for the workload, the profile is re-simulated with them applied (for example the new floor and schedule), giving the **tuned present**. Re-platform savings are measured against the tuned present.
- **Couldn't price.** An option that is couldn't price for the Region appears in the comparison with that label and no number.

### 4.5 Break-even curves

For a pair (present or tuned present P, alternative A), define `C_X(k)` as the modeled monthly cost of X when the demand series is scaled by a traffic multiplier k. Every `r_h`, and every demand-driven driver, is multiplied by k; floors and fixed fees are not.

- **Grid.** `k` takes 41 log-spaced points from 0.05 to 20 (**design parameter**). The chart's x-axis is labelled in the workload's own unit ("requests per month", "messages per month").
- **Break-even.** `k*` solves `C_P(k) = C_A(k)` by bisection on the P50 curves (§4.7), tolerance 0.1%. There can be zero, one or two crossings (an option with a floor and a lower slope crosses once; tiered prices can create a second). All are reported. "No crossing in range" is shown as "A is cheaper at every traffic level from 5% to 20× today's" (or the reverse).
- **What the chart shows.** The P50 curves with their P10–P90 band, a vertical line at **k = 1** (the customer's actual traffic), a shaded band for the workload's 12-week traffic range (`min..max` monthly totals of tier H, rescaled), and the trend line from `trend_month_pct` extended six months.
- **Stored facts.** `k*` and the margin `C_P(1) − C_A(1)` are stored as `F-breakeven-<workload>-<option>`. They drive the drift check (§7).

### 4.6 Discounts held: never discounted present against list-price alternative

Commitments come from the existing `commitment` table (Savings Plans and EC2/RDS RIs with `ends_at`) and from the bill's amortised `EffectiveCost`.

1. **List comparison first.** `present_list` and `alt_list` are always both shown.
2. **Effective comparison.**
   - `present_effective` is the billed `EffectiveCost`.
   - `alt_effective = alt_list × (1 − d_portable)`. `d_portable` is the discount the customer's held commitments deliver today on the usage being moved (`1 − EffectiveCost / ListCost` on those lines). It counts only where **every** commitment providing it carries over to the target under the catalogue's `commitment_portability` table:

     | Held | Carries over to |
     |---|---|
     | Compute Savings Plan | EC2 (any family, size, AZ, Region, OS, tenancy), Fargate, Lambda; the EC2 part of ECS Managed Instances and of Lambda Managed Instances (not their fees) |
     | EC2 Instance Savings Plan | EC2 in the same family and Region only |
     | EC2 Reserved Instance | EC2 matching the reservation (size flexibility to verify, DC22) |
     | RDS Reserved Instance | RDS instances of the reserved class (Aurora serverless ACUs: not covered, to verify DC22) |
     | Savings Plans and Lambda Web Functions or MicroVMs | Not stated (judge gap 6): treated as **not** carrying over |

   - Otherwise `d_portable = 0`, and the commitment's remaining cost on the moved usage, from the move date to `ends_at`, is added to the one-off cost as **stranded commitment**. Worst case: we assume nothing else in the account absorbs it, and the report says so.
3. **Fees are never discounted.** The ECS Managed Instances fee, the EKS Auto Mode fee and the LMI fee carry no discount (sourced statements in §3.3).
4. **No "up to" figures in any formula.** A move never assumes a future commitment. Where the alternative would be eligible for commitments the customer doesn't hold, the report adds one line linking to the commitments advisor (R8) and puts no number in the saving.
5. **Stay-and-tune moves** on committed usage use the same rule. A Graviton move away from an EC2 Instance Savings Plan family carries the stranded share.

### 4.7 Uncertainty: seeded Monte Carlo

**Draws.** N = 2,000 per (workload, option) (**design parameter**; drift uses N = 500). Each draw samples:

| Input | Distribution |
|---|---|
| Month of traffic | Block bootstrap of 30 days from the last 56 days of tier H, sampling weekdays from weekdays and weekend days from weekend days, so diurnal and weekly shape are kept |
| Calibration slope `b` | Normal(b̂, se(b̂)), truncated at 0 |
| Option sizing unknowns | Lambda `mem_gb` ∈ {0.5, 1, 2}; cache-hit share U[0.5, 0.95]; per-instance concurrency for LMI U[1, 4] × vCPU (**design parameters**) |
| Model error | U[−\|ε\|, +\|ε\|] from §4.3 |
| Migration effort, dual-run days | Triangular(min, mode, max) from the catalogue |

Prices and held discounts are fixed, from the Price List and the bill.

**Outputs.** P10, P50 and P90 of the monthly saving (effective basis), of one-off cost and of payback months.

**Reproducibility.** `numpy.random.Generator(PCG64(SeedSequence(entropy=int.from_bytes(facts_hash[:16], "big"), spawn_key=(stable_u32(workload_id), stable_u32(option_id)))))`. `stable_u32` is the first 4 bytes of SHA-256 of the id. The numpy version is pinned and recorded in `map_report.plan.method`. A golden test fixes the P10/P50/P90 of a fixture profile to the cent, so an RNG or library change that alters results fails CI and needs a deliberate bump.

### 4.8 Payback

```
one_off   = effort_days × engineer_day_cost
          + dual_run_days × (present_daily + alt_daily)
          + stranded_commitment
payback   = one_off / monthly_saving        (per draw; P10/P50/P90 reported)
```

`engineer_day_cost` is a new workspace setting (admins; the viewer's currency through the existing FX path). There is **no default**. If it is unset:

- the report shows effort in engineer-days and the cash parts of the one-off cost;
- it says "Set your team's day rate to see payback";
- the recommendation gate (§4.9) uses only the cash part.

### 4.9 Ranking and gates

1. **ADR-023 resilience moves first.** M11 and M12 keep their position (AC6).
2. **Stay-and-tune moves (§5)** are next, ordered by P50 saving per engineer-day of effort.
3. **Re-platform moves (§6)** are shown as **recommendations** only if all of these hold:
   - the application passed the price-the-present gate (§4.3);
   - no veto evaluates to `true`, and no `on_unknown: block` veto evaluates to `unknown`;
   - P10 of monthly saving against the tuned present is > 0;
   - P50 payback ≤ 12 months (**design parameter**), when a day rate is set;
   - confidence ≥ medium.
4. **Everything else** goes in the **"Other ways to run it"** table with a plain reason: "costs more", "couldn't price", "blocked: needs more than 30 minutes per request", "couldn't check: we can't see your runtime", "not enough history".
5. **At most one re-platform recommendation per workload:** the highest P50 saving among those passing the gate. The others stay in the table.

Detect thresholds in §5 and §6 are **screening only**. They decide which options are evaluated. They can never create a recommendation; only the cost model and the gates above can.

---

## 5. Stay and tune (moves M13–M23)

These change settings inside the current deployment model. They come first because they are cheaper to do, easy to undo and keep the architecture the customer already runs.

**Common fields.**

- Pillar order: Operational excellence, Security, Reliability, Performance efficiency, Cost optimisation, Sustainability (ADR-023 §6).
- Well-Architected ids are the consolidated ids in use since 16 Nov 2026. `COST05`, `COST04` and `REL07` are cited at question level until their best-practice ids are pinned (DC13).
- Every saving below is computed by §4 on the effective basis with P10/P50/P90. The formula given is the P50 core.
- IaC templates are CloudFormation and Terraform snippets rendered from facts, as in ADR-023.
- None of these moves is applied by Cloudoptics (AC8).

### M13 Scale on target tracking, with warmup

- **Detect.** ASG or ECS service with only step or simple policies, or no policy, and `peak_to_mean_h ≥ 1.5`. Or an ASG with target tracking but default instance warmup not set.
- **Requires.** Scaling configuration readable (2.2.0). Answers: none.
- **Saving.** Present units minus simulated units under target tracking at the present (or 50%) target, over the 30-day profile, × unit price.
- **Pillars.** +1, 0, +1, +1, +1, +1.
- **WA ids.** COST06-BP03, PERF02-BP04, REL07.
- **Sources.**
  - "We strongly recommend that you use target tracking scaling policies to scale on metrics like average CPU utilization or average request count per target."
  - "we strongly recommend that you enable and configure the default instance warmup. It is not enabled or configured by default."
  - ECS: "Target tracking is the easiest mode to use."
- **Confidence.** High if R² ≥ 0.7 and history ≥ 28 days; medium otherwise.
- **Steps and IaC.** `AWS::AutoScaling::ScalingPolicy` with `TargetTrackingConfiguration` (predefined `ASGAverageCPUUtilization` or `ALBRequestCountPerTarget`); `DefaultInstanceWarmup` on the group. For ECS: `AWS::ApplicationAutoScaling::ScalingPolicy` with `ECSServiceAverageCPUUtilization`.
- **Rollback.** Delete the policy and restore the previous policies (their configuration is quoted in the move card).
- **safe_without_answers.** Yes.

### M14 Scheduled scaling for the daily and weekly shape

- **Detect.** `diurnal_amplitude ≥ 1.0` or `weekend_ratio ≤ 0.5`, with the shape stable: the correlation of each of the last 4 weeks' `weekly[168]` with their mean is ≥ 0.8. The present minimum capacity is held all hours.
- **Requires.** Scaling configuration. Answers: busiest time (used for the time zone and to check the schedule against the customer's view); live and down-time (for the floor).
- **Saving.** Σ over hours of (present floor − scheduled floor) × unit price, where the scheduled floor is the 95th-percentile need for that hour-of-week across the last 8 weeks, never below the two-AZ floor (§4.2). Target tracking stays on top.
- **Pillars.** 0, 0, 0, 0, +2, +1.
- **WA ids.** COST08-BP01, COST08-BP03, SUS02-BP01.
- **Sources.** Scheduled actions "set desired (optionally min/max) at a time, one-time or recurring"; "You can create a maximum of 125 scheduled actions per Auto Scaling group."
- **Confidence.** High if 8 weeks of history and the shape is stable; otherwise medium.
- **Steps and IaC.** `AWS::AutoScaling::ScheduledAction` pairs (scale-down, scale-up) per weekday class. For ECS: Application Auto Scaling scheduled actions (reading existing ones needs Q8).
- **Rollback.** Delete the scheduled actions; restore the previous min.
- **safe_without_answers.** No. A wrong schedule under-provisions the busiest hour.

### M15 Predictive scaling, forecast-only first

- **Detect.** ASG (or ECS service) whose demand repeats daily (the M14 stability test), `ramp_5m_p99 ≥ 1.5` (scale-out lags), and a minimum capacity held high to cover morning ramps (`floor_util ≤ 0.5`). No predictive policy exists.
- **Requires.** At least 24 hours of data (AWS minimum); 14 days recommended ("two weeks being ideal" on ECS). Answers: live and down-time.
- **Saving.** Lower the floor to the M18 level, with predictive scale-out covering the ramps: (present floor − new floor) × hours × unit price. Shown only after the customer has run forecast-only for at least 7 days and the forecast metric tracks actual load (mean absolute percentage error ≤ 20%, a **design parameter**, read from `PredictiveScalingLoadForecast`). Before that, the card is "turn on forecast-only to check" with no saving.
- **Pillars.** +1, 0, +1, +1, +1, 0.
- **WA ids.** COST08-BP01, PERF02-BP04.
- **Sources.** Uses "up to the past 14 days" and gives an hourly forecast "for the next 48 hours"; "it will not scale in to remove capacity"; "this metric must have at least 24 hours of data."
- **Confidence.** Medium; high once forecast accuracy is measured.
- **Steps and IaC.** `PredictiveScalingConfiguration` with `Mode: ForecastOnly`, later `ForecastAndScale`; `SchedulingBufferTime` from the boot time. AWS: "Use caution when allowing the maximum capacity to be automatically increased"; we never set `MaxCapacityBreachBehavior` to increase.
- **Rollback.** Switch back to forecast-only, or delete the policy.
- **safe_without_answers.** Yes for the forecast-only step; no for lowering the floor.

### M16 Warm pool instead of a high floor for slow boots

- **Detect.** ASG whose minimum is above the M18 floor, with a long boot time (scaling-activity gap between launch and InService from `DescribeAutoScalingGroups` instances, or default warmup ≥ 300 s), and no warm pool.
- **Requires.** Scaling configuration. Answers: live and down-time.
- **Saving.** (Present floor − M18 floor) × hours × instance price, minus the warm pool's stopped-instance cost (EBS GB-month and attached Elastic IPs only).
- **Pillars.** 0, 0, +1, +1, +1, +1.
- **WA ids.** COST08-BP03, PERF02-BP04.
- **Sources.** "With stopped instances, you pay only for the volumes that you use and the Elastic IP addresses attached to the instances."
- **Confidence.** Medium (boot time is estimated).
- **Steps and IaC.** `AWS::AutoScaling::WarmPool` with `PoolState: Stopped`.
- **Rollback.** Delete the warm pool; restore min.
- **safe_without_answers.** No.

### M17 Mixed instances with Spot above an On-Demand base

- **Detect.** ASG with ≥ 2 instances, no mixed-instances policy, Linux, `nonroot_volumes = 0`, and a stateless signal (target group health checks, no instance-store data).
- **Requires.** Q-A5 ("any copy can be replaced at any moment") = yes. Not for applications with live = live and down-time = minutes unless the On-Demand base covers the two-AZ floor. Spot price history (our account, T24).
- **Saving.** (Units above the On-Demand base) × hours × (on-demand price − Spot price P50 over the last 30 days for the diversified instance set). The Spot price is drawn per Monte Carlo sample from the 30-day history. "Up to 90%" is never used.
- **Pillars.** −1, 0, −1, 0, +2, +1.
- **WA ids.** COST07-BP01.
- **Sources.**
  - Spot fits "stateless, fault-tolerant, or flexible applications".
  - Two-minute interruption warning.
  - "We don't recommend the lowest-price strategy because it has the highest risk of interruption"; price-capacity-optimized is recommended.
  - Capacity Rebalancing "attempts to proactively replace the Spot Instances … that have received an EC2 instance rebalance recommendation."
- **Confidence.** Medium.
- **Steps and IaC.** `MixedInstancesPolicy` with `OnDemandBaseCapacity` = two-AZ floor, `SpotAllocationStrategy: price-capacity-optimized`, ≥ 3 instance types in the same size class, `CapacityRebalance: true`, and no maximum price set ("if you specify a maximum price, your instances will be interrupted more frequently").
- **Rollback.** Set `OnDemandPercentageAboveBaseCapacity: 100`.
- **safe_without_answers.** No.

### M18 Right-size the minimum capacity

- **Detect.** `floor_util ≤ 0.5`: the configured minimum is more than twice what the 5th-percentile hour needs at the present target.
- **Requires.** Answers: live and down-time (the floor never goes below two units for live, low-tolerance applications).
- **Saving.** (Present min − new min) × hours where the floor binds × unit price.
- **Pillars.** 0, 0, −1, 0, +2, +1.
- **WA ids.** COST06-BP02, PERF02-BP03, SUS02-BP01.
- **Sources.** "When scaling policies are set, they cannot decrease the group's desired capacity lower than the minimum capacity." PERF02-BP03: "A recommendation drawn from a quiet week under-sizes a workload that spikes monthly." For that reason the floor uses the full tier-H history (up to 365 days), not 14 days.
- **Confidence.** High with ≥ 90 days of history; medium with 28–89; not shown with fewer.
- **Steps and IaC.** Set `MinSize`.
- **Rollback.** Restore `MinSize`.
- **safe_without_answers.** No.

### M19 Graviton for Auto Scaling groups and Fargate (extends ADR-023 M3)

- **Detect.** An x86 ASG with an Arm family priced in the Region (Price List); or an x86 Fargate service (bill usage type).
- **Requires.** Answers given (rebuild needed); `platform = linux`. Fargate Arm is not available on EKS Fargate.
- **Saving.** Units × hours × (x86 price − Arm price) from the Price List, same size. Held-commitment carry-over per §4.6.
- **Pillars.** −1, 0, 0, 0/+1, +2, +2.
- **WA ids.** COST06-BP02, SUS03-BP04.
- **Sources.** Graviton "up to 20% less than comparable x86-based Amazon EC2 instances" (claim only); Fargate Linux/Arm rates on the Fargate pricing page.
- **Confidence.** Medium (application compatibility couldn't be checked).
- **Steps and IaC.** Launch template override with the `…g` type, or task definition `runtimePlatform.cpuArchitecture: ARM64`.
- **Rollback.** Revert the override.
- **safe_without_answers.** No. Conflicts with M17 on the same instance set: M19 first, then M17 re-evaluated.

### M20 ECS service: right floor and schedule

- **Detect.** ECS service with fixed `desiredCount` and no scalable target, or a minimum above the M18 floor, with `peak_to_mean_h ≥ 1.5`.
- **Requires.** Scaling configuration. Answers: live and down-time.
- **Saving.** As M13 and M18, with Fargate task pricing (or the EC2 cluster with bin-packing).
- **Pillars.** +1, 0, +1, +1, +1, +1.
- **WA ids.** COST06-BP03, PERF02-BP04.
- **Sources.** ECS service auto scaling: "Minimum capacity 0 allowed"; "Application Auto Scaling turns off scale-in processes while Amazon ECS deployments are in progress."
- **Confidence.** High with Container Insights task counts; medium otherwise.
- **Steps and IaC.** `AWS::ApplicationAutoScaling::ScalableTarget` + target tracking policy.
- **Rollback.** Deregister the scalable target; restore `desiredCount`.
- **safe_without_answers.** Only the target-tracking part; the floor change needs answers.

### M21 Lambda provisioned concurrency: right-size or schedule

- **Detect.** Provisioned-concurrency GB-s on the bill with `ProvisionedConcurrencyUtilization` Maximum ≤ 0.5 in ≥ 50% of hours, or provisioned concurrency held through `quiet_hour_share ≥ 0.3`.
- **Requires.** Answers: Q-A6 (first-request delay). If Q-A6 = "no", only scheduling (keep provisioned concurrency in busy hours), never removal.
- **Saving.** Provisioned GB-s removed × provisioned-concurrency price, minus the added on-demand GB-s at the standard rate.
- **Pillars.** 0, 0, 0, −1, +2, +1.
- **WA ids.** COST08-BP03, COST06-BP02.
- **Sources.**
  - "You pay for the amount of concurrency you configure, and for the period of time you configure it."
  - Target tracking on `LambdaProvisionedConcurrencyUtilization`; scheduled scaling "for predictable traffic".
  - Provisioned concurrency is "rounded up to the nearest five minutes".
- **Confidence.** Medium until T14.
- **Steps and IaC.** Application Auto Scaling scalable target on `lambda:function:ProvisionedConcurrency` with scheduled actions and target tracking.
- **Rollback.** Restore the fixed configuration.
- **safe_without_answers.** No.

### M22 Leave EKS extended support

- **Detect.** `eks_cluster.version` is in the extended-support range on the EKS versions page (1.32–1.34 on 15 Dec 2026, refreshed quarterly), or extended-support cluster-hours appear on the bill (usage type, T19).
- **Requires.** Nothing.
- **Saving.** Cluster-hours × (extended − standard rate) from the Price List: $0.50 per cluster-hour on 15 Dec 2026, read at run time.
- **Pillars.** −1, +1, 0, 0, +2, 0.
- **WA ids.** COST09-BP01.
- **Sources.**
  - Standard $0.10 and extended $0.60 per cluster-hour.
  - "A minor version is under standard support in Amazon EKS for the first 14 months after it's released."
  - Extended support is on by default and billing starts when standard support ends; upgrade rollback within 7 days.
- **Confidence.** High (bill-based).
- **Steps.** Upgrade the control plane one minor version at a time to a standard-support version, then node groups. Link to the EKS upgrade guide.
- **Rollback.** Within 7 days, per the EKS docs.
- **safe_without_answers.** No (version upgrades can break workloads).

### M23 Aurora: Standard ↔ I/O-Optimized

- **Detect.** Aurora cluster whose I/O charges (bill usage type) exceed 25% of its Aurora spend over 30 days (switch to I/O-Optimized). Or an I/O-Optimized cluster where the modeled Standard cost is lower (switch back).
- **Requires.** Nothing beyond the bill.
- **Saving.** Present Aurora cost − the other configuration priced from the Price List on the same instance-hours or ACU-hours, storage and I/O quantities.
- **Pillars.** 0, 0, 0, 0, +1, 0.
- **WA ids.** COST07-BP01, COST06-BP02.
- **Sources.** Aurora pricing page: I/O-Optimized pays off "if I/O spend exceeds 25% of total". "Up to 40%" is a claim only.
- **Confidence.** High (bill-based).
- **Steps and IaC.** Cluster `StorageType: aurora-iopt1` / `aurora`. How often the configuration can be switched is to verify (DC23); the card shows it once verified.
- **Rollback.** Switch back, subject to DC23.
- **safe_without_answers.** Yes.

---

## 6. Re-platform moves (M24–M36), vetoes and answers

### 6.1 Moves

Each re-platform move:

- evaluates its target option(s) through §4;
- is gated by §4.9;
- is never `safe_without_answers`;
- has a **"before you move" checklist** in its steps (the caveats from `on_unknown: caveat` vetoes, in plain words);
- has a rollback that is always "keep the old deployment running for the dual-run period and switch traffic back". Route 53 weighted routing is used where the front door changes, as AWS's App Runner migration guide does.

| # | Move | Detect (screening) | Target option(s) | Requires (answers and facts) | Pillars (OE, Sec, Rel, Perf, Cost, Sus) | WA ids | Key sources |
|---|---|---|---|---|---|---|---|
| M24 | ASG or EC2 → ECS on Fargate (Express Mode for HTTP services) | Linux, no GPU; `cpu_p95 ≤ 40%` or `floor_util ≤ 0.5`; instance count ≤ 20 (**design parameter**) | `ecs_fargate`, `ecs_express_mode` | Four answers; Q-A5 = yes (tasks are replaceable); R² ≥ 0.5 | +1, +1, 0, 0, +1, 0 | PERF02-BP01, COST05, COST06-BP01 | Decision guide: containers for "HTTP services in other languages, long-running processes, or workloads that need more runtime control"; Express Mode "no additional charge" |
| M25 | ASG, EC2 or ECS → Lambda (spiky, low duty) | `zero_hour_share ≥ 0.3` or `busy_share ≤ 0.1`; `latency_max_s ≤ 1,800`; Linux; no GPU | `lambda_event` + front-door assembly (keep ALB with Lambda target / API Gateway HTTP API / function URL; cheapest non-vetoed) | Four answers; Q-A5 = yes; Q-A6 (prices provisioned concurrency if no or unanswered) | +1, +1, 0, −1, +2, +2 | PERF02-BP01, COST05, SUS02-BP01 | "you typically pay less with Lambda at lower traffic volumes"; cold start "from under 100 milliseconds to over 1 second" |
| M26 | Lambda → ECS on Fargate or Express Mode (steady, high duty) | `busy_share ≥ 0.5` and `zero_hour_share ≤ 0.05` and `quiet_hour_share ≤ 0.1` | `ecs_fargate`, `ecs_express_mode` | Four answers | −1, 0, 0, +1, +2, +1 | PERF02-BP01, COST05, SUS02-BP04 | "the per-second resource billing of Fargate tends to be more economical for sustained, high-throughput workloads" |
| M27 | Lambda → Lambda Managed Instances (steady, keep the function model) | As M26, and Lambda compute cost is the larger part of the function's cost | `lambda_managed_instances` | Four answers; thread-safety caveat | −1, 0, 0, +1, +1, +1 | PERF02-BP01, SUS02-BP04, COST07-BP01 | "Ideal for steady-state workloads without unexpected traffic spikes"; 15% fee not discounted |
| M28 | ECS on Fargate → ECS Managed Instances (large, steady) | `busy_share ≥ 0.6`, mean service vCPU ≥ 16 (**design parameter**), Linux | `ecs_managed_instances` | Four answers; no singleton task that must run > 14 days | −1, 0, 0, 0, +1, +1 | COST06-BP01, SUS02-BP04 | "Similar to migrating to Fargate, but you retain access to Amazon EC2 capabilities"; 14-day drain; fee per instance |
| M29 | ECS on EC2 or MI → Fargate (low cluster utilisation) | Cluster instance `cpu_p95 ≤ 30%`; task sizes known (Container Insights `CpuReserved`/`MemoryReserved`, or Compute Optimizer current config, T21) | `ecs_fargate` | Four answers; task sizes known, else couldn't price | +1, +1, 0, 0, +1, +1 | COST06-BP01, PERF02-BP01 | Fargate task sizes; per-second billing |
| M30 | Small EKS cluster → ECS | Control-plane fee ≥ 25% of the cluster's compute + fee cost; ≤ 3 nodes on average; no Fargate profile | `ecs_fargate` or `ecs_ec2` (cheapest) | Four answers; confidence ≤ medium (metrics-only, §2.7); M22 evaluated first | +1, 0, 0, 0, +2, +1 | PERF02-BP01, COST05 | Control plane $0.10 / $0.60 per cluster-hour; ECS orchestration "no additional charge" |
| M31 | App Runner → ECS Express Mode (status-driven) | `apprunner_svc` with cost on the bill | `ecs_express_mode` | Four answers; shown even if it costs more | 0, 0, +1, 0, ±, 0 | COST09-BP01, PERF02-BP01 | "we decided to close AWS App Runner to new customers … we do not plan to introduce new features"; Express Mode "preserves App Runner's operating simplicity"; blue/green with Route 53 weights; keep App Runner 24–48 h |
| M32 | Static content: S3 serving the internet → S3 + CloudFront; Amplify static (no SSR usage on the bill) → S3 + CloudFront | S3 bucket with data-transfer-out on the bill and no CloudFront in the application; or Amplify data-served cost with zero SSR usage types | `s3_cloudfront` (`cloudfront_payg`) | None beyond the bill | 0, +1, 0, +1, +1, +1 | COST04, PERF02-BP01 | "Free for origin fetches from any AWS origin such as Amazon Simple Storage Service (S3)"; always-free 1 TB / 10M requests |
| M33 | Aurora provisioned → Aurora serverless | `cpu_p95 / cpu_avg ≥ 3` or `quiet_hour_share ≥ 0.3`. Min 0 only if live ≠ live or down-time ∈ {a day, longer}; otherwise min 0.5 | `aurora_serverless` | Four answers; V-AURORA-PAUSE for min 0; confidence low until DC8 | +1, 0, 0 (−1 with min 0), 0, +2, +2 | COST06-BP01, SUS02-BP01 | "You aren't charged for instance capacity while an instance is in the paused state."; resume ≈ 15 s (30 s+ after 24 h); blockers |
| M34 | Aurora serverless → provisioned (steady) | `ServerlessDatabaseCapacity` p05 ≥ 0.6 × p95 over 28 days | `aurora_provisioned` | Four answers | 0, 0, 0, +1, +1, 0 | COST07-BP01, SUS02-BP04 | Aurora pricing (ACU-hour vs instance-hour) |
| M35 | DynamoDB on-demand → provisioned with autoscaling | Consumed units smooth: per-minute p99 ≤ 2 × hourly mean in ≥ 90% of hours | `dynamodb_provisioned` | live/down-time (throttling risk) | −1, 0, −1, 0, +2, 0 | COST07-BP01, COST08-BP02 | Provisioned "billed hourly for provisioned not consumed"; autoscaling target 70% (DC19) |
| M36 | DynamoDB provisioned → on-demand | Provisioned utilisation ≤ 30% on average, or `ThrottledRequests` > 0 in ≥ 5% of hours | `dynamodb_on_demand` | None (safe direction for reliability), but the switch-frequency limit applies (DC19) | +1, 0, +1, 0, +1, +1 | COST08-BP02, SUS02-BP01 | On-demand request-unit pricing |

**Confidence rules common to M24–M36.**

- **High:** the price-the-present check is within ±5%; ≥ 56 days of tier H; tier F complete; R² ≥ 0.7; no caveat vetoes; all prices resolved; all required answers given.
- **Medium:** any one of the high conditions is weaker (28–55 days of tier H, R² from 0.5 to 0.7, one caveat veto), or the workload is metrics-only EKS, or Lambda memory is derived before T14 passes. The ±5% present check is a gate, not a confidence level: below it there is no re-platform advice at all.
- **Low:** otherwise. Low is never a recommendation.

### 6.2 Front-door assemblies for Lambda targets (M25)

The move evaluates up to three assemblies and keeps the cheapest that no veto blocks:

1. existing ALB with a Lambda target group;
2. API Gateway HTTP API;
3. Lambda function URL.

The ALB is removed from the workload's cost only in assemblies 2 and 3, and only if the workload is its sole user; otherwise its allocated share stays.

### 6.3 Veto table (hard constraints)

**Semantics.**

- `when` is evaluated with three-valued logic over the facts.
- `true` blocks the option for that workload.
- `unknown` follows `on_unknown`: `block` (shown as "couldn't check: …") or `caveat` (allowed, confidence capped at medium, and the check goes into "before you move").

`vetoes.yaml` is versioned with the options catalogue. Each veto carries its source and the judge row where one applies.

| Veto | Applies to | `when` (blocks) | on_unknown | Source / judge row |
|---|---|---|---|---|
| V-LAMBDA-TIMEOUT | `lambda_event` | `profile.latency_max_s > 1800` (per request, or per job for queue consumers) | **block** (a queue consumer with no duration metric cannot be checked) | Quotas page, 1,800 s (row 1). **Never 900 s**: a unit test asserts the value is 1800, against the stale decision guide (row 47) |
| V-LAMBDA-TIMEOUT-LMI | `lambda_managed_instances` | sync: `latency_max_s > 1800`; async/ESM: `> 5400` | block | Quotas page (row 1) |
| V-WEBFN-LIMITS | `lambda_web_functions` | `latency_max_s > 900` or memory per environment > 2 GB or vCPU > 2 | block | Quotas page (row 8) |
| V-APIGW-TIMEOUT | Assemblies with API Gateway | HTTP API: `latency_max_s > 30`; REST: `> 29` (raisable for Regional/private by quota request, never for edge-optimized) | block | Rows 32, 33 |
| V-PAYLOAD | Lambda sync (6 MB), ALB → Lambda (1 MB request and response), API Gateway (10 MB) | `profile.bytes_per_req_avg > limit` | **caveat** (the maximum request size couldn't be checked; average only) | Rows 2, 31, 32, 33 |
| V-LONG-CONN | `lambda_event`, `lambda_web_functions`, API Gateway assemblies | `nlb_present` or `apigw_websocket_on_bill` or `conn_lifetime_est_s > 60` (**design parameter**) or ALB `idle_timeout_s > 60` | caveat | ALB Lambda target: no WebSockets (row 31); Lambda does not fit "persistent network connections" |
| V-GPU | Fargate, EKS Fargate, Lambda (except LMI GPU types) | `node.gpu_family` | block | Rows 12, 20 |
| V-WINDOWS | Lambda, ECS MI, Fargate Spot, EKS Fargate, Web Functions | `node.platform == 'windows'` | block | Rows 16, 20; Fargate Spot Linux only |
| V-WINDOWS-ARM | Arm variants | Windows on Arm | block | Fargate: Windows x86_64 only |
| V-ARM-EKS-FARGATE | `eks_fargate` arm64 | variant arm64 | block | Row 20 |
| V-DAEMONSET | `eks_fargate` | the cluster runs DaemonSets (pod objects are not readable, so always unknown in v1) | caveat | "Daemonsets aren't supported on Fargate." (row 20) |
| V-FARGATE-SIZE | Fargate | unit vCPU > 32 or memory > 244 GB | caveat | Row 12 |
| V-LAMBDA-MEM | `lambda_event` | required memory per request > 10,240 MB | caveat | Row 3 |
| V-RUNTIME-NODE | `lambda_web_functions` | runtime ≠ Node.js | **block** (runtime couldn't be checked, so always blocked in v1) | Row 10 |
| V-REGION | Any | option not available in the workload's Region (Price List presence or the explicit list) | block | Rows 10, 11, 44 |
| V-PRIVATE | Function URL, Web Functions | `lb_scheme == 'internal'` (the present front door is private) | block | Function URLs public only (row 43); Web Functions no PrivateLink (row 8) |
| V-LOCAL-STATE | Fargate, Lambda, Spot, MI, Auto Mode | `nonroot_volumes > 0` or `single_instance and not in ASG` or Q-A5 = no | caveat if Q-A5 unanswered; **block** if Q-A5 = no | Spot fits "stateless, fault-tolerant, or flexible applications"; managed node lifetimes |
| V-COLD-START | `lambda_event` without provisioned concurrency | live and Q-A6 = no | caveat if unanswered (provisioned concurrency is priced in); no veto once provisioned concurrency is priced | "Cold start duration varies from under 100 milliseconds to over 1 second" |
| V-SPOT | Spot variants | live and down-time ∈ {minutes} and On-Demand base < two-AZ floor | block | Two-minute notice; EKS: use On-Demand for "applications that are fault intolerant" |
| V-MI-14D | `ecs_managed_instances` | a singleton task (desired 1, no load balancer) on a live application with down-time = minutes | block | "Long-running tasks (exceeding 14 days) are not suitable" (row 16) |
| V-AUTO-21D | `eks_auto_mode` | as V-MI-14D with 21 days | block | Row 19 |
| V-CUSTOM-AMI | MI, Auto Mode | instances run a non-Amazon AMI (`DescribeImages` owner ≠ amazon) | caveat | Bottlerocket only, no custom AMIs (rows 16, 19) |
| V-NON-HTTP | `ecs_express_mode` | the workload has no HTTP(S) front door | block | Express Mode is for "Web applications and APIs" |
| V-THREAD-SAFETY | `lambda_managed_instances` | always unknown | caveat | "thread safety is your responsibility" |
| V-AURORA-PAUSE | `aurora_serverless` min 0 | `rds_proxy_attached` or `global_cluster_member` or logical/binlog replication or any provisioned instance in the cluster or `DatabaseConnections` Minimum > 0 in every hour, or (live and down-time ∈ {minutes, hours}) | block | Row 34; judge §4 (dev/test or no stringent SLO) |
| V-AURORA-ENGINE | `aurora_serverless` min 0 | Aurora PostgreSQL < 16.3/15.7/14.12/13.15 or MySQL < 3.08.0 | block | Row 34 |
| V-FLATRATE-FEATURES | `cloudfront_flat_rate` | distribution uses multi-tenant, continuous deployment or real-time logs; or monthly usage > allowance | **block** (configuration not read: always unknown in v1) | Row 36; judge §4 |
| V-DDB-SWITCH | DynamoDB moves | switched capacity mode within the AWS limit (DC19) | caveat | DC19 |
| V-T-SUSTAINED | `ec2_burstable_t` | `cpu_p95` above the type's baseline (Price List or docs attribute, DC16) | block | Burstable docs |

**The judge's "dangerous to rely on" list, as rules:**

| Judge item | Rule in this ADR |
|---|---|
| Lambda "15 minutes" | V-LAMBDA-TIMEOUT uses 1,800 s, and LMI async/ESM uses 5,400 s. A test pins both values to the quotas page |
| Savings Plan / RI "up to" percentages; the ECS "17–26% / 52%" | Schema forbids numeric discounts; only held discounts from the bill count (§4.6); the ECS figures are discarded |
| CloudFront flat-rate (prices, features, delivery adjustment) | Pro and Business couldn't price (DC3); V-FLATRATE-FEATURES blocks; never recommended in v1 |
| GetMetricData $0.01 per 1,000 and the datapoint cap | Rate from the Price List at run time (DC2); plan fits 100,800 per call and the 396,000/s quota (§2.3) |
| Aurora min 0 ACU | V-AURORA-PAUSE and V-AURORA-ENGINE; min 0 only for non-live or down-time ≥ a day; min 0.5 is not scale-to-zero |
| LMI scale-to-zero and the $160.36 example | LMI priced with its 3-instance default floor; idle "unknown"; example unused (DC7) |
| Web Functions as a "cheaper Lambda" | Couldn't price; V-RUNTIME-NODE, V-REGION, V-WEBFN-LIMITS |
| ECS MI 14-day and Auto Mode 21-day lifetimes | V-MI-14D, V-AUTO-21D |
| Aurora DSQL prices and idle | Unpriced; never a target (DC4) |
| Fargate Windows rate card; LMI and Auto Mode Oregon fees | Never used; Price List per Region only |
| IAM data-bearing actions | §1.2 Deny list (including `ec2:GetLaunchTemplateData`); API Gateway stage GETs and CloudFront `GetDistribution` stay excluded |

### 6.4 Answers

The four ADR-023 questions (live, down-time, data sensitivity, busiest time) gate these moves as in ADR-023 §6. S5b adds **two optional questions** to the same screen. Without them, the moves that need them are listed but not recommended; every other move still runs.

| Id | Question (as shown) | Answers | Why it is needed | Moves it gates |
|---|---|---|---|---|
| Q-A5 | "Can any running copy of this app be replaced at any moment without losing data?" | yes / no / don't know | Whether a server keeps data on its own disk or memory is invisible to settings and metrics (non-root volumes are only a partial signal). AWS ties Spot and managed-lifetime capacity to stateless workloads. A wrong guess loses data | M17, M24, M25, M28, M29 (V-LOCAL-STATE) |
| Q-A6 | "Can users wait about a second on the first request after a quiet spell?" | yes / no / don't know | AWS states cold starts range "from under 100 milliseconds to over 1 second". No metric tells us whether the customer's users tolerate that. "No" or no answer prices in provisioned concurrency, which is conservative | M21, M25 (V-COLD-START) |

A third candidate, "What language is the app written in?", would unlock Lambda Web Functions (Node.js only). It is **not** added in v1. Web Functions are also couldn't price, so the answer would change nothing yet (Q10).

`map_group_answer` gains `replaceable` and `first_request_delay` (§9). Data sensitivity "personal" or "payment or health" adds the ADR-023 Security note to any move that changes network paths (M24, M25, M30, M32).

---

## 7. Drift check

**Job.** `costmap.drift(connection)` runs daily at `53 4 * * *`, after `costmap.poll` (03:23) and the profile top-up. It runs for connections with `map_access = on` and template ≥ 2.2.0. For each confirmed application with a stored report:

1. Append tier D (last 48 h, hourly; overlapping hours overwritten) to the stored series.
2. Recompute the profile features on the rolling last 28 days.
3. For the present (tuned, if tune moves were accepted by the customer marking them "done") and the top three alternatives by last P50 saving, recompute monthly cost at P50 (Monte Carlo N = 500, same seeding rule with the day's `facts_hash`).
4. Compute the margin `m = (C_present − C_alt) / C_present`.

**State machine** per (workload, option), stored in `map_drift_state`. All thresholds are **design parameters**, tuned by the back-test (§8b):

```
clear    → watching  when m ≥ +0.10 and P10 saving > 0           (first day)
watching → crossed   when that holds 7 consecutive days
watching → clear     when it fails on any day
crossed  → clear     when m ≤ +0.03 for 14 consecutive days
```

The gap between entering at +10% for 7 days and leaving at +3% for 14 days is the hysteresis band. A workload hovering near break-even does not flap.

**Reverse direction.** A recommendation already shown is withdrawn ("this no longer saves money") only when its own `m` stays ≤ 0 for 14 consecutive days.

**Telling the customer.** A move to `crossed` creates a line in the weekly email digest (email is the only channel, ADR-014), for example: "Your *shop* app's traffic has changed: running it on Lambda would now cost about $X less a month. Open the report to see why." It also creates an in-app badge on the application. It never sends one email per event.

**Cost.** Tier D only: about 34 metrics per typical application per day (§2.3). The drift job never calls the Price List per run; it uses the cached `price_catalog` rows, refreshed weekly.

---

## 8. Outside judges and acceptance criteria

These judges are independent of the model's own reasoning and run on the staging account and the design-partner accounts (the same set as ADR-023 §12). Results are stored in `map_judge_run` and summarised on an internal page.

**(a) Price the present.**

- **Test:** modeled list cost against billed `list_cost_usd` per judged application (§4.3), last 30 complete days.
- **Pass:** within ±5% for ≥ 90% of judged applications.
- **Also reported:** the share of applications "not judged" (coverage below 80%), the error distribution, and the effective-basis error.

**(b) Back-test.** For applications with ≥ 12 months of tier H:

- fit the profile, calibration and option choice on months 1–9 only;
- then price the chosen option **and** the present on months 10–12 actual traffic;
- report:
  - the present-model error against the actual bill for months 10–12 (a true out-of-sample check);
  - the alternative's predicted cost (from months 1–9) against its cost recomputed on months 10–12 traffic (model-on-model: the alternative was never billed, so this measures traffic drift, not price truth);
  - whether the month 1–9 recommendation still holds on months 10–12;
  - the share of applications where the P10–P90 band contained the realised figure.

Reported honestly, with no pass threshold. Applications with less history are listed as "not enough history".

**(c) Compute Optimizer cross-check.** This uses `compute-optimizer:Get*` on the resource role. Where both judge the same resource:

- EC2 instances and ASGs (CO needs ≥ 30 hours of data in 14 days);
- ECS services on Fargate (CO needs 24 hours, and no step or target-tracking policy on both CPU and memory, per judge gap 7);
- Lambda functions (≤ 1,792 MB, ≥ 50 invocations in 14 days).

The two are compared on direction (up, down, same) and size. Every disagreement gets a reason code:

| Code | Meaning |
|---|---|
| `lookback` | CO uses 14 days by default (93 with paid enhanced metrics); we use up to 365 days in tier H |
| `sampling` | CO uses "the maximum utilization point within each five-minute time interval"; we use hourly averages and maxima |
| `objective` | CO sizes the instance; we price a scaling or model change |
| `memory_blind` | No memory metric on either side |
| `co_excluded` | Outside CO's coverage rules above |
| `scaling_policy` | Our move changes the scaling policy, which CO does not model |
| `unexplained` | None of the above |

**Target:** 0 `unexplained` on design partners. Reported honestly; it does not block a release.

**(d) No veto violations.** A Hypothesis property test generates workloads (profiles, graph attributes, answers including unknowns, Regions, prices). It asserts that:

- no recommended option has a `true` veto or an `unknown` `block` veto;
- no `closed_to_new_customers` option is ever a target;
- no Lambda target is recommended with `latency_max_s > 1800`;
- the plan is deterministic: the same `facts_hash` gives the same plan bytes.

At least 10,000 examples run per CI build; a fixed seed corpus is kept.

**Pass for S5b** = (a) and (d) hold. (b) and (c) are reported in the acceptance summary as they come out, including any failure. PRD 5b exit gate (no move marked safe causes an outage in the beta) continues to apply. No re-platform move is ever marked safe.

---

## 9. Data model and migrations

Migrations follow ADR-023's (numbers taken at merge). Every new table has:

- `tenant_id`;
- `ENABLE` + `FORCE ROW LEVEL SECURITY` and the `tenant_isolation` policy on `app_current_tenant()`;
- the app role as non-owner;
- an entry in `privacy/deletion.py` `TABLES` and in the cross-tenant and data-version guard lists;
- indexes leading with `(tenant_id, connection_id …)` (standards S9, S14).

```sql
map_workload (tenant_id, snapshot_id, workload_id text, group_id uuid, kind text
  check (kind in ('asg','ec2_set','ecs_service','eks_cluster','lambda_fn','apprunner_svc','static_site','db')),
  node_ids text[], front_door_ids text[], data_store_ids text[],
  primary key (snapshot_id, workload_id))

map_scaling_config (tenant_id, snapshot_id, node_id text, source text   -- autoscaling | application-autoscaling | eks_nodegroup
  , config jsonb,                -- allow-listed fields only (§1.1); never user data
  coverage text check (coverage in ('ok','denied','not_called','template_too_old')),
  primary key (snapshot_id, node_id, source))

map_metric_series (tenant_id, connection_id, metric_key text,  -- namespace|metric|dims|stat
  period_s int check (period_s in (60, 3600)), start_at timestamptz, values real[],
  fetched_at timestamptz, primary key (connection_id, metric_key, period_s))
  -- tier H kept for 400 days, tier F for 15 days; trimmed in the writing transaction

map_profile (id uuid pk, tenant_id, connection_id, workload_id text, snapshot_id uuid,
  computed_at timestamptz, window_h tstzrange, window_f tstzrange,
  features jsonb, calibration jsonb,      -- a, b, se_b, r2
  coverage jsonb,                         -- per metric: ok | absent_zero | couldnt_check
  metrics_requested int, cw_cost_usd numeric(12,6), cw_price_version text,
  facts_hash bytea)

map_option_eval (tenant_id, report_id uuid, workload_id text, option_id text, variant text,
  status text check (status in ('recommended','listed','blocked','couldnt_price','couldnt_check')),
  list_month_usd numeric(18,6), effective_month_usd numeric(18,6),
  saving_p10 numeric(18,6), saving_p50 numeric(18,6), saving_p90 numeric(18,6),
  one_off jsonb, payback jsonb, break_even jsonb, vetoes jsonb, confidence text,
  primary key (report_id, workload_id, option_id, variant))

map_drift_state (tenant_id, connection_id, workload_id text, option_id text,
  state text check (state in ('clear','watching','crossed')), days_in_state int,
  last_margin numeric(8,5), since date, updated_at timestamptz,
  primary key (connection_id, workload_id, option_id))

map_judge_run (id uuid pk, tenant_id, connection_id, kind text
  check (kind in ('present','backtest','compute_optimizer')), run_at timestamptz,
  options_version text, results jsonb)
```

**Changes to existing tables:**

- `map_group_answer`: adds `replaceable text check (replaceable in ('yes','no','unknown'))` and `first_request_delay text check (first_request_delay in ('yes','no','unknown'))`.
- `cost_resource_daily`: adds `list_cost_usd numeric(18,6) null` (FOCUS `ListCost`, already aggregated in `ingestion/aggregate.py`), backfilled from stored Parquet by re-aggregation for the retained months. This amends ADR-023's "`cost_resource_daily` … unchanged".
- `map_cost`: adds `list_cost_usd`.
- `map_report`: adds `options_version text`, `vetoes_version text`, `profile_ids uuid[]`. `plan` gains the deployment section; `method` records the numpy version and Monte Carlo N.
- Workspace settings: `engineer_day_cost numeric(12,2) null`, `engineer_day_currency text`.

**Retention.**

- Profiles: the last 3 per workload, plus any a report points to.
- `map_metric_series` as above.
- `map_option_eval` lives with its report.
- `map_judge_run`: 400 days.

`price_catalog` is unchanged and gains rows for the new services (it is not tenant data).

## 10. Jobs, API and screens

### Jobs (Procrastinate, queue `costmap`)

- **`costmap.scaling(snapshot)`.** Runs after `costmap.discover`. Assumes the **resource** role; reads §1.1 per Region (four Regions at a time; paginated to the end; adaptive retry with a per-tenant client, standards S5–S7); writes `map_scaling_config`. AccessDenied on any new action is recorded as coverage `template_too_old`, and the UI offers the 2.2.0 update.
- **`costmap.profile(connection)`.** Daily at `33 4 * * *`. Builds the query plan (§2.3) and fetches only missing ranges: tier H in full on the first build, tier D daily, tier F weekly. Writes series and profiles. `defer_once` key `costmap-profile:{connection_id}`. Time-bounded; on failure it records coverage and keeps the previous profile readable (S16).
- **`costmap.drift(connection)`.** Daily at `53 4 * * *` (§7).
- **`costmap.report(group)`.** ADR-023 job; now also runs §4 and writes `map_option_eval`.
- **`costmap.judge(connection)`.** Monthly after the bill closes, staging and design partners only (feature flag). Runs (a), (b) and (c).
- **Our-account jobs:**
  - `catalogue.verify_prices` (weekly);
  - `catalogue.freshness` (daily);
  - `pricing.spot_history` (daily; EC2 Spot prices by AZ id for Regions in use).

### API

| Route | Access |
|---|---|
| `GET /v1/tenants/{t}/map/applications/{g}/profile` | Viewers and up: features, series (downsampled), coverage, CloudWatch cost |
| `GET …/map/applications/{g}/options` | Viewers and up: comparison table (`map_option_eval`) for the latest report |
| `GET …/map/applications/{g}/options/{workload}/{option}/break-even` | Viewers and up: curve points, band, k*, marker |
| `GET …/map/applications/{g}/drift` | Viewers and up |
| `PUT …/map/applications/{g}/answers` | Members and admins (ADR-023 route; accepts the two new fields) |
| `POST …/map/applications/{g}/moves/{move}/done` | Members and admins: marks a tune move as done, so drift uses the tuned present |
| `PATCH /v1/tenants/{t}/settings` (`engineer_day_cost`) | Admins |

All routes:

- go through `require_role` and route membership (standards S11, S12);
- appear in the route-table tests;
- return only allow-listed fields (S13);
- are unreachable with a connect-invite session.

### Screens

All screens use plain words, WCAG 2.2 AA, a text alternative for every chart, and "couldn't check", never "missing".

1. **How it runs** (application page tab):
   - a 24 × 7 heat grid of the weekly shape;
   - the request-rate distribution;
   - busy share and quiet hours in words ("Quiet 9 hours a day; busiest weekdays 10:00–12:00 Lagos time");
   - the scaling settings we read;
   - what we couldn't check;
   - "Reading these numbers costs you about $X a month in CloudWatch charges."
2. **Tune what you have.** Move cards M13–M23 in the ADR-023 card format, with a "mark as done" button. Marking a move done changes nothing in AWS.
3. **Other ways to run it.**
   - **Table:** option, monthly cost (today's traffic) with P10–P90, saving, effort, payback, confidence, and status ("recommended", "costs more", "blocked: …", "couldn't check: …", "couldn't price: …").
   - **Row detail:** the break-even chart with "your traffic today" marked, and the "before you move" checklist.
4. **Answers.** The ADR-023 four questions plus Q-A5 and Q-A6, each with a "why we ask" line.
5. **Settings.** Team day rate (admins).

### Report sections added to ADR-023 §10.6

New sections 4a–4c go between ADR-023 sections 3 (optimised diagram) and 4 (per-recommendation blocks). The appendix gains one item.

- **4a. How it runs.** Profile summary with fact ids, the weekly shape chart, and the scaling settings read.
- **4b. Tune what you have.** Stay-and-tune recommendations as ADR-023 recommendation blocks, plus P10/P50/P90.
- **4c. Other ways to run it.** The comparison table, one break-even chart per recommended or close option, payback, discounts applied (list and effective), stranded commitments, and the "why not" reason for every option not recommended.
- **Appendix (added).** **Model checks:** price-the-present result for this application, Price List versions, options and vetoes versions, Monte Carlo N and seed rule, and the latest Compute Optimizer agreement for its resources.
- **Optimised diagram.** It includes a recommended re-platform move as a graph transform, as ADR-023 §10.3 step 4 does. Removed nodes are ghosted and the target option's nodes are added.

**Narrative.**

- The ADR-023 §10.4 validator is extended: P10, P50 and P90 figures, k*, effort days and payback months must appear in the pack exactly as formatted.
- Option ids and veto ids must exist.
- The model may not name an option that is not in `map_option_eval` for that report.
- Prices, savings, percentiles, break-even and payback are always rendered from the plan, never written by the model.

## 11. "What we couldn't see" additions (ADR-023 §11)

| Item | How to let us see more |
|---|---|
| Scaling settings (template below 2.2.0) | Update the stack to 2.2.0 |
| ECS scheduled scaling and predictive forecasts | Q8 |
| Lambda Managed Instances scaling limits | Q9 |
| Lambda memory, runtime and timeout settings | Not offered (ADR-023 Q2); memory is derived from the bill |
| Kubernetes autoscalers (HPA, Karpenter, Cluster Autoscaler) | Q12 (future) |
| Server memory use | CloudWatch agent (the customer's choice; it costs them custom-metric charges) |
| ECS task sizes on EC2 | Container Insights (customer's choice, extra cost) |
| Largest request size, connection lifetimes | Not available from metrics; shown as "before you move" checks |
| CloudFront distribution features | Not offered (ADR-023 Q2) |
| Options we couldn't price | Listed with reasons; re-checked weekly |

## 12. Stages (PR-sized)

| Stage | Scope | Acceptance criteria | Real-account and doc checks |
|---|---|---|---|
| **S5b.1 Permissions and scaling settings** | Template 2.2.0 (`ScalingConfiguration` Sid, resource-role Deny, StackSet), CI guards, `costmap.scaling` collector, `map_scaling_config`, coverage `template_too_old`, `cost_resource_daily.list_cost_usd` + backfill | Policy matches §1; Deny has exact names and no wildcard; no Allow matched by a Deny; allow-list hook passes; billing-only and map-off connections unaffected; no user-data field stored (fixture test with a launch-template response containing `userData` proves the collector never calls it) | T11, T13 |
| **S5b.2 Profile** | Query planner and packer, token bucket, series storage and trimming, features §2.4, calibration §2.5, Lambda memory derivation, CloudWatch cost from the Price List, "How it runs" tab | Property test: no planned call exceeds 100,800 datapoints or 500 queries; tiers within retention; features match hand-computed fixtures; absent-means-zero rules per metric; CloudWatch cost shown | T12, T14, T16, T22, T23; DC2, DC12, DC14 |
| **S5b.3 Options catalogue** | Schema, `vetoes.yaml`, `facts.yaml`, v1 entries §3.3, Price List resolver, Spot history job, freshness CI, weekly price check, quarterly task in the release checklist | Every entry has sources and `verified_at` ≤ 120 days; no numeric price in YAML; factor-in-quote check; App Runner closed with successor; unresolved price → couldn't price | T17, T24; DC1, DC3, DC4, DC5, DC6, DC7, DC10, DC15, DC16, DC17, DC18 |
| **S5b.4 Price the present** | Driver mappers for present models, price check, model check, coverage rule, gate, judge (a) harness | Price check within 1% on fixtures; judge (a) runs on staging; gate suppresses re-platform for failing apps | T13, T15, T18, T19, T21 |
| **S5b.5 Stay and tune** | M13–M23 with detect, saving, cards, IaC, rollback, "mark done" | Each move's detect and saving match hand-computed fixtures; answer gates hold; Graviton/Spot conflict order | DC13, DC19, DC23 |
| **S5b.6 Uncertainty, break-even, discounts, payback** | Monte Carlo with seeding, break-even solver and chart data, discount portability, stranded commitments, day-rate setting | Golden test (P10/P50/P90 to the cent); same `facts_hash` gives identical plan bytes; no "up to" figure reachable in formulas; fees never discounted | DC22 |
| **S5b.7 Re-platform and vetoes** | M24–M36, assemblies, veto engine (three-valued), Q-A5/Q-A6, "before you move" lists | **Judge (d)**: property test ≥ 10,000 examples, zero violations; V-LAMBDA-TIMEOUT pinned to 1,800 s and 5,400 s | DC8, DC9, DC11 |
| **S5b.8 Report and screens** | Report sections 4a–4c and appendix, "Other ways to run it", break-even chart, validator extension, accessibility | Every number in the new sections traces to the pack; validator fallback tested; axe clean; text alternatives for charts | |
| **S5b.9 Drift** | `costmap.drift`, `map_drift_state`, hysteresis, digest line, badge | State machine unit tests (enter, flap suppression, exit, reverse withdrawal); one digest line per crossing | |
| **S5b.10 Judges and acceptance** | Back-test (b), Compute Optimizer cross-check (c), internal acceptance page, C1 effort calibration form | **(a)** ≥ 90% of judged apps within ±5% on staging and design partners; **(d)** holds; (b) and (c) reported in full | |

### Real-account tests (staging account and two design partners)

| Test | What it checks |
|---|---|
| T11 | 2.2.0 update on staging: the six actions succeed; `DescribeAutoScalingGroups` and `DescribePolicies` responses contain no user data; StackSet members follow |
| T12 | A `GetMetricData` call of 5 × 20,160 datapoints (and one of 11 × 8,760) returns with no `NextToken`; how the CloudWatch line on the bill counts metrics (usage type and quantity per call) |
| T13 | How free-tier usage and its list cost appear in FOCUS `ListCost` / CUR for Lambda, CloudFront and CloudWatch |
| T14 | Lambda: `FunctionName` dimension; memory derived from billed GB-s ÷ `Duration` Sum against the console value on 3 staging functions (within 5%) |
| T15 | Fargate `line_item_resource_id` form (task or service) and the vCPU/GB usage types per task |
| T16 | ALB connection-lifetime estimate against a known WebSocket service and a known short-request service on staging |
| T17 | Price List service codes, usage types and filters for: Lambda (x86, arm64, provisioned concurrency, function URL, streaming), Fargate (x86, Arm, storage), ECS MI fee, EKS standard and extended, Auto Mode fee, Web Functions, API Gateway tiers, CloudFront PAYG and flat-rate presence, Aurora ACU and I/O-Optimized, DynamoDB request units and RCU/WCU-hours, ElastiCache serverless, Lightsail, CloudWatch `GetMetricData`; plus instance vCPU and memory attributes |
| T18 | `DescribeDBClusters` serverless capacity fields (min, max, auto-pause); `DescribeDBProxyTargets` identifies a proxied cluster; `DescribeGlobalClusters` membership |
| T19 | EKS extended-support usage type on the bill against `DescribeCluster.version` |
| T20 | `application-autoscaling:DescribeScalableTargets` and `DescribeScalingPolicies` for ECS, DynamoDB, Lambda provisioned concurrency and Aurora replicas |
| T21 | Compute Optimizer `GetECSServiceRecommendations` returns the current task CPU and memory (a task-size source that avoids `DescribeTaskDefinition`) |
| T22 | ASG group metrics off: fallback order for `units_h` (`HealthyHostCount`, snapshot desired) gives the expected series |
| T23 | App Runner CloudWatch namespace and dimensions, if any |
| T24 | `DescribeSpotPriceHistory` from our account returns Availability Zone **IDs** usable against the customer's AZ ids |

### Documentation checks (before the stage that needs them)

| Check | What it settles |
|---|---|
| DC1 | App Runner closure date on the product page (judge row 15) |
| DC2 | GetMetricData rate in the CloudWatch Price List against the pricing page (row 24) |
| DC3 | CloudFront flat-rate Pro and Business prices; whether flat-rate plans are in the Price List (row 37) |
| DC4 | Aurora DSQL prices and idle behaviour (row 41) |
| DC5 | Lambda Arm rate and the full duration tier table (Price List) |
| DC6 | Web Functions idle billing; Savings Plans coverage of Web Functions and MicroVMs |
| DC7 | Lambda Managed Instances scale-to-zero billing |
| DC8 | ACU-to-memory equivalence for sizing Aurora serverless from a provisioned instance |
| DC9 | DynamoDB consumed capacity units against request units; meaning of hourly Maximum on 1-minute aggregated metrics |
| DC10 | ECS Express Mode quotas (services, tasks, shared-ALB limits): not found by the research |
| DC11 | API Gateway WebSocket idle and maximum duration; function URL payload limit |
| DC12 | Scope of the 396,000 datapoints/s quota (account or account and Region); whether paginated calls re-bill metrics; how percentile statistics count |
| DC13 | Best-practice ids and titles under COST05, COST04 and REL07 |
| DC14 | `NewConnectionCount` on ALB; Lambda dimension names; HTTP API and DynamoDB namespace strings |
| DC15 | Fargate Spot price source |
| DC16 | T-family surplus credit rate and baseline per type |
| DC17 | ALB LCU dimension thresholds (judge row 30) |
| DC18 | HTTP API 512 KB metering increment |
| DC19 | DynamoDB capacity-mode switch limits; autoscaling default target |
| DC20 | ElastiCache serverless ECPU demand metric |
| DC21 | Cross-AZ data transfer rate (Price List) |
| DC22 | RI size flexibility; RDS RI coverage of Aurora serverless |
| DC23 | How often Aurora storage configuration can be switched |

**C1 effort calibration.** Design partners report actual engineer-days for every move they carry out. The ranges in §3.5 are revised quarterly.

## Consequences

- **Cost model, not rules of thumb.** Customers get an answer to "is this the right way to run it?" that is priced against their own bill and traffic, with the uncertainty shown. A wrong model of the present suppresses re-platform advice instead of producing confident nonsense.
- **Cheap, reversible moves come first,** and re-platform savings are never counted on top of savings that tuning alone would get.
- **One more template bump (2.2.0)** that each customer must apply. Without it, scaling-setting moves can't run.
- **CloudWatch reads cost the customer a little money** (about a cent per application per month at the rate the research read). We show it from the Price List at run time.
- **Several 2026 options are listed but not recommended in v1.** Web Functions, CloudFront flat-rate, DSQL, EKS Fargate and Auto Mode are couldn't price or couldn't check. That is honest, but less exciting.
- **EKS advice is weaker than ECS advice** until the Kubernetes question (Q12) is answered.
- **Upkeep.** The catalogue needs a quarterly re-verification and a weekly price check. A stale entry fails CI by design.
- **Design parameters are explicit** (thresholds, N, hysteresis, effort ranges) and are tuned from the back-test and C1. Their values will change, and each change bumps `options_version`.
- **`cost_resource_daily` gains `list_cost_usd`.** This is a change to an ADR-023 "unchanged" table.

## Alternatives rejected

- **Compute Optimizer alone.** It sizes instances, functions and Fargate tasks, but has no scaling-policy recommendations ("not stated"). It does not compare deployment models, has a 14-day default lookback, and excludes ECS services with target tracking on CPU and memory. It is used as a judge (§8c), not as the engine.
- **An LLM choosing or ranking architectures.** PRD §9 rules out AI-written whole architectures, and it would not be reproducible or auditable. The model only writes prose from the pack.
- **VPC Flow Logs, tracing or log reads for traffic shape.** PRD §9 ("requiring traffic logs or tracing"), customer cost, and `logs:*` reads return data. Front-door metrics give the request series we need.
- **Hard-coded rate cards.** The judge found price tables that did not render, Region-specific examples, and unverified plan prices. The Price List at run time is the only rate source.
- **Using AWS "up to X%" figures as savings.** They are maxima, not rates (judge).
- **A fixed break-even utilisation (for example "Lambda below 30% duty").** AWS states no numeric break-even. Ours is computed per workload from its own profile and prices.
- **Reading Kubernetes objects through an EKS access entry now.** It would need a new trust relationship inside the customer's cluster. Not designed in (D3); raised as Q12.
- **Asking the customer for runtime, payload sizes and connection patterns up front.** That is too many questions. Two optional answers cover the risks metrics can't; the rest become "before you move" checks.
- **Pricing at the 5-minute tier for 63 days.** It adds a third fetch for little gain over the 1-hour (shape) and 1-minute (bursts) tiers.

## Open questions for the founder

These are the only decisions this ADR needs. Each has a recommended default.

- **Q8.** Add `application-autoscaling:DescribeScheduledActions` (returns ECS, DynamoDB, Aurora-replica and Lambda provisioned-concurrency scheduled scaling: recurrence, min, max; no secrets) and `application-autoscaling:GetPredictiveScalingForecast` (returns the hourly load and capacity forecast for ECS predictive scaling; no secrets) to the resource role in 2.2.0? Without them, M14 and M15 for ECS can't see existing schedules or forecasts and say so. **Recommended: yes**, in 2.2.0, so customers update once.
- **Q9.** Add `lambda:GetFunctionScalingConfig` (returns `MinExecutionEnvironments` and `MaxExecutionEnvironments` for Lambda Managed Instances functions; no environment variables or code; access level Read)? It is the only way to see an LMI function's floor. It must sit in the resource role, because the map role denies `lambda:GetFunction*`. **Recommended: yes**, with the exact-name Deny in §1.2.
- **Q10.** Approve the two new optional answers Q-A5 ("can any copy be replaced at any moment") and Q-A6 ("can users wait about a second after a quiet spell"), and **not** add a language question in v1? **Recommended: yes and not now.**
- **Q11.** Team day rate for payback: a workspace setting with no default (payback hidden until set), or a default we choose? **Recommended: no default**, because any number we pick would be invented.
- **Q12.** (Future, not designed in.) Should Cloudoptics ever ask for **Kubernetes API read access** (an EKS access entry with a read-only view of HPA, Karpenter NodePools and Cluster Autoscaler settings)? It would lift EKS advice from metrics-only, but it adds a trust path inside the customer's cluster and reads objects that may hold configuration values. **Recommended: revisit after design partners say how many run EKS.**
- **Q13.** Show options we couldn't price (Web Functions, CloudFront flat-rate, DSQL) in the "Other ways to run it" table with the reason, or hide them? **Recommended: show**, labelled "couldn't price yet", because customers will ask about new AWS launches.
- **Q14.** Which plan includes S5b? The PRD puts the map in Growth; S5b adds CloudWatch read costs to the customer's AWS bill. **Recommended: Growth, with the cost line shown before the first profile.**

## Sources

All accessed 15 Dec 2026 unless stated. Research files: `cloudoptics-reports/costmap-s5b-research/compute-options.md`, `scaling-and-traffic.md`, `data-edge-static.md`; judge: `judge-verdict.md` (36 live fetches, 47 facts). "Unconfirmed" marks the judge's UNSUPPORTED rows.

**Compute options**
- EC2 On-Demand pricing: https://aws.amazon.com/ec2/pricing/on-demand/
- Choosing an AWS compute service (decision guide, updated 13 Nov 2026): https://docs.aws.amazon.com/decision-guides/latest/decision-guides/choosing-aws-compute-service.html
- Fargate or Lambda? (decision guide, updated 21 Aug 2026; stale on the Lambda timeout): https://docs.aws.amazon.com/decision-guides/latest/decision-guides/fargate-or-lambda.html
- EC2 Spot: https://aws.amazon.com/ec2/spot/ ; termination notices https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html ; interruptions https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-interruptions.html
- Savings Plans (compute pricing): https://aws.amazon.com/savingsplans/compute-pricing/ ; Reserved Instances: https://aws.amazon.com/ec2/pricing/reserved-instances/
- AWS Graviton: https://aws.amazon.com/ec2/graviton/ ; burstable instances: https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances.html
- ECS pricing: https://aws.amazon.com/ecs/pricing/ ; Fargate pricing: https://aws.amazon.com/fargate/pricing/
- Fargate task definitions and sizes: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html ; Fargate (Spot warning): https://docs.aws.amazon.com/AmazonECS/latest/developerguide/AWS_Fargate.html
- ECS Managed Instances: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ManagedInstances.html
- ECS Express Mode: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-overview.html
- App Runner availability change: https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html ; product page (closure date unconfirmed): https://aws.amazon.com/apprunner/
- EKS pricing: https://aws.amazon.com/eks/pricing/ ; Kubernetes versions: https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html ; managed node groups: https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html ; Karpenter best practices: https://docs.aws.amazon.com/eks/latest/best-practices/karpenter.html ; EKS on Fargate: https://docs.aws.amazon.com/eks/latest/userguide/fargate.html ; Auto Mode: https://docs.aws.amazon.com/eks/latest/userguide/automode.html
- Lambda pricing: https://aws.amazon.com/lambda/pricing/ ; quotas: https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html ; concurrency: https://docs.aws.amazon.com/lambda/latest/dg/lambda-concurrency.html ; SnapStart: https://docs.aws.amazon.com/lambda/latest/dg/snapstart.html ; Managed Instances: https://docs.aws.amazon.com/lambda/latest/dg/lambda-managed-instances.html
- What's New: LMI scale to zero (17 Nov 2026) https://aws.amazon.com/about-aws/whats-new/2026/11/aws-lambda-managed-instances-scale-to-zero/ ; Web Functions https://aws.amazon.com/about-aws/whats-new/2026/10/aws-lambda-web-functions/ ; MicroVMs https://aws.amazon.com/about-aws/whats-new/2026/06/aws-lambda-microvms/
- Lightsail pricing: https://aws.amazon.com/lightsail/pricing/ ; Batch pricing: https://aws.amazon.com/batch/pricing/ ; Elastic Beanstalk pricing: https://aws.amazon.com/elasticbeanstalk/pricing/ ; Step Functions pricing: https://aws.amazon.com/step-functions/pricing/

**Scaling configuration** (base https://docs.aws.amazon.com/autoscaling/ec2/userguide/)
- asg-capacity-limits.html, as-scaling-target-tracking.html, as-scaling-simple-step.html, ec2-auto-scaling-scaling-cooldowns.html, ec2-auto-scaling-default-instance-warmup.html, ec2-auto-scaling-scheduled-scaling.html, predictive-scaling-policy-overview.html, predictive-scaling-create-policy.html, predictive-scaling-customized-metric-specification.html, ec2-auto-scaling-predictive-scaling.html, ec2-auto-scaling-metrics.html, ec2-auto-scaling-warm-pools.html, instance-refresh-overview.html, allocation-strategies.html, mixed-instances-groups-set-up-overview.html, ec2-auto-scaling-mixed-instances-groups-instance-weighting.html, ec2-auto-scaling-capacity-rebalancing.html
- EC2 Auto Scaling pricing: https://aws.amazon.com/ec2/autoscaling/pricing/
- Application Auto Scaling: https://docs.aws.amazon.com/autoscaling/application/userguide/what-is-application-auto-scaling.html , …/aas-predictive-scaling-how-it-works.html , …/aas-create-predictive-scaling-policy.html ; PredefinedMetricSpecification: https://docs.aws.amazon.com/autoscaling/application/APIReference/API_PredefinedMetricSpecification.html
- ECS service auto scaling and predictive scaling: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-auto-scaling.html , https://docs.aws.amazon.com/AmazonECS/latest/developerguide/predictive-auto-scaling.html , https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-autoscaling-stepscaling.html
- EKS scaling: https://docs.aws.amazon.com/eks/latest/userguide/horizontal-pod-autoscaler.html , https://docs.aws.amazon.com/eks/latest/best-practices/cas.html , https://docs.aws.amazon.com/eks/latest/userguide/autoscaling.html , https://docs.aws.amazon.com/eks/latest/best-practices/cost-opt-compute.html
- Lambda concurrency controls: https://docs.aws.amazon.com/lambda/latest/dg/configuration-concurrency.html , https://docs.aws.amazon.com/lambda/latest/dg/provisioned-concurrency.html , https://docs.aws.amazon.com/lambda/latest/dg/monitoring-concurrency.html

**Permissions (data-bearing responses and access levels)**
- Service Authorization Reference: https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html , https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelastickubernetesservice.html ; machine-readable form https://servicereference.us-east-1.amazonaws.com/v1/<service>/<service>.json
- DescribeAutoScalingGroups: https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_DescribeAutoScalingGroups.html ; LaunchConfiguration: https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_LaunchConfiguration.html
- ResponseLaunchTemplateData: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ResponseLaunchTemplateData.html ; DescribeInstanceAttribute: https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstanceAttribute.html
- ECS ContainerDefinition / DescribeTaskDefinition: https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerDefinition.html , https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_DescribeTaskDefinition.html
- Lambda GetFunction, FunctionConfiguration: https://docs.aws.amazon.com/lambda/latest/api/API_GetFunction.html , https://docs.aws.amazon.com/lambda/latest/api/API_FunctionConfiguration.html

**CloudWatch and metrics**
- Concepts (retention): https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html
- GetMetricData: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html ; quotas: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_limits.html
- CloudWatch pricing: https://aws.amazon.com/cloudwatch/pricing/ ; Price List bulk file (CloudWatch publicationDate 2026-12-11, Lambda 2026-12-10): https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudWatch/current/us-east-1/index.json
- Metric pages: ALB https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html ; NLB https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-cloudwatch-metrics.html ; API Gateway REST https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-metrics-and-dimensions.html ; HTTP API https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-metrics.html ; CloudFront https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/programming-cloudwatch-metrics.html , https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/viewing-cloudfront-metrics.html ; Lambda https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-types.html ; ECS https://docs.aws.amazon.com/AmazonECS/latest/developerguide/available-metrics.html , https://docs.aws.amazon.com/AmazonECS/latest/developerguide/cloudwatch-metrics.html ; Container Insights ECS https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Container-Insights-metrics-ECS.html ; EKS https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Container-Insights-metrics-EKS.html , https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/ContainerInsights.html ; EC2 https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/viewing_metrics_with_cloudwatch.html ; CloudWatch agent https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-collected-by-CloudWatch-agent.html , https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch-Agent-Configuration-File-Details.html ; RDS https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html , https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/monitoring-cloudwatch.html , https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/dimensions.html ; Aurora https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html ; DynamoDB https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html ; SQS https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-available-cloudwatch-metrics.html , https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/monitoring-using-cloudwatch.html

**Methods, Well-Architected and Compute Optimizer**
- Well-Architected release notes (consolidation, 16 Nov 2026): https://docs.aws.amazon.com/wellarchitected/latest/framework/release-notes.html
- Best practices used (base https://docs.aws.amazon.com/wellarchitected/latest/framework/): perf02.html, perf02-bp01.html, perf02-bp02.html, perf02-bp03.html, perf02-bp04.html, perf02-bp05.html, cost04.html, cost05.html, cost06.html, cost07.html, cost08.html, cost09.html, rel07.html, rel10-bp01.html, sus02.html, sus03-bp04.html
- Compute Optimizer: https://docs.aws.amazon.com/compute-optimizer/latest/ug/what-is-compute-optimizer.html , https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html , https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-ecs-recommendations.html , https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html , https://docs.aws.amazon.com/compute-optimizer/latest/ug/metrics.html

**Front doors, static hosting, data and network**
- Elastic Load Balancing pricing: https://aws.amazon.com/elasticloadbalancing/pricing/ ; ALB quotas: https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html ; ALB attributes: https://docs.aws.amazon.com/elasticloadbalancing/latest/application/edit-load-balancer-attributes.html ; Lambda targets: https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html ; how ELB works: https://docs.aws.amazon.com/elasticloadbalancing/latest/userguide/how-elastic-load-balancing-works.html ; NLB listeners: https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-listeners.html
- API Gateway pricing: https://aws.amazon.com/api-gateway/pricing/ ; REST quotas: https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html ; account limits: https://docs.aws.amazon.com/apigateway/latest/developerguide/limits.html ; HTTP API quotas: https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-quotas.html
- Lambda function URLs: https://docs.aws.amazon.com/lambda/latest/dg/urls-configuration.html , https://docs.aws.amazon.com/lambda/latest/dg/furls-http-invoke-decision.html
- CloudFront: pay-as-you-go https://aws.amazon.com/cloudfront/pricing/pay-as-you-go/ ; pricing https://aws.amazon.com/cloudfront/pricing/ ; flat-rate plans https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/flat-rate-pricing-plan.html ; What's New https://aws.amazon.com/about-aws/whats-new/2025/11/aws-flat-rate-pricing-plans/ , https://aws.amazon.com/about-aws/whats-new/2026/05/cloudfront-configurable-premium-flat-rate-plans/ , https://aws.amazon.com/about-aws/whats-new/2026/09/cloudfront-flat-rate-pricing-plans-api/
- S3 pricing: https://aws.amazon.com/s3/pricing/ ; Amplify Hosting: https://aws.amazon.com/amplify/amplifyhosting/ , https://aws.amazon.com/amplify/pricing/
- RDS pricing: https://aws.amazon.com/rds/pricing/ ; Multi-AZ: https://aws.amazon.com/rds/features/multi-az/ ; on-demand DB instances: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_OnDemandDBInstances.html
- Aurora pricing: https://aws.amazon.com/rds/aurora/pricing/ ; auto-pause: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html ; What's New https://aws.amazon.com/about-aws/whats-new/2024/11/amazon-aurora-serverless-v2-scaling-zero-capacity/ , https://aws.amazon.com/about-aws/whats-new/2026/04/aurora-serverless-smarter-scaling/ , https://aws.amazon.com/about-aws/whats-new/2026/08/aurora-serverless-instant-12-acu-scaling/ ; blog https://aws.amazon.com/blogs/database/aurora-serverless-faster-performance-enhanced-scaling-and-still-scales-down-to-zero/
- Aurora DSQL (prices unconfirmed): https://docs.aws.amazon.com/aurora-dsql/latest/userguide/billing-metering.html , https://aws.amazon.com/rds/aurora/dsql/pricing/ , https://aws.amazon.com/rds/aurora/dsql/faqs/ , https://aws.amazon.com/about-aws/whats-new/2025/05/amazon-aurora-dsql-generally-available/
- RDS Proxy pricing: https://aws.amazon.com/rds/proxy/pricing/
- DynamoDB pricing: https://aws.amazon.com/dynamodb/pricing/on-demand/ , https://aws.amazon.com/dynamodb/pricing/provisioned/
- ElastiCache pricing: https://aws.amazon.com/elasticache/pricing/ ; MemoryDB pricing: https://aws.amazon.com/memorydb/pricing/
- SQS, SNS, EventBridge pricing: https://aws.amazon.com/sqs/pricing/ , https://aws.amazon.com/sns/pricing/ , https://aws.amazon.com/eventbridge/pricing/
- VPC pricing (public IPv4, NAT, gateway endpoints): https://aws.amazon.com/vpc/pricing/ ; regional NAT gateway: https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateways-regional.html , https://aws.amazon.com/about-aws/whats-new/2025/11/aws-nat-gateway-regional-availability/ ; PrivateLink pricing: https://aws.amazon.com/privatelink/pricing/

**Standards followed by the build**
- Cost map standards checklist (S1–S17): `.superpowers/sdd/2026-12-15-costmap-s1-aws/standards.md` and its sources (IAM confused deputy and third-party access, SDK retry behaviour, REL05-BP03, Builders' Library timeouts and retries, PostgreSQL RLS prescriptive guidance, SaaS Lens SEC 2, OWASP API Security Top 10 2023).

**Where the sources contradicted each other, and what we follow**
- **Lambda timeout:** the quotas page (30 min; 90 min for LMI async/ESM) wins over the Fargate-or-Lambda guide (15 min, updated 21 Aug 2026).
- **EKS Auto Mode US East fee:** the scaling research's c6a.2xlarge row ($0.03672/h on $0.306/h) was confirmed. The compute research's Oregon examples are not used as US East rates; the Price List is used either way.
- **Savings Plans figures:** "up to 66%/72%" are maxima; the ECS "17–26% / 52%" extractor figures are discarded.
- **Amplify:** the pay-as-you-go page and the plan-tier page disagree, so Amplify is not priced.
- **NAT:** prices on the VPC page are Ohio examples; N. Virginia comes from the Price List.
