# ADR-024: Deployment-model recommendations on AWS: workload profile, deployment-option catalogue, cost models and break-even

**Status:** Accepted 15 Dec 2026 (proposed and revised after independent review the same day; founder answers under "Decisions (15 Dec 2026)"). Parent: ADR-023 (application cost map on AWS, accepted 15 Dec 2026). **Amendments X1–X15 proposed 20 Dec 2026** with the S5b implementation plan, which moves all of S5b into the January 2027 client pilot (PRD v2 stage 3d); X16 (24–25 Dec 2026) and X20 (22 Dec 2026) record decisions taken while S5b was built, which the founder can override. They are under "Amendments (proposed, 20 Dec 2026)". **X3 was accepted on 20 Dec 2026** (FQ9 = a); every other amendment is still proposed. **State on 31 Dec 2026:** most of S5b is built. An amendment marked **BUILT** names the code that does what it says. Where a built amendment changes a section above, the code follows the amendment, and the section keeps its original text until the founder accepts the amendment set; an *As built* note in that section says where the two differ. Built is not accepted: the founder can still change what was built for a proposed amendment.

This ADR specifies a new cost-map stage **S5b**. It runs after ADR-023's S5 (moves); its output is consumed by S6 (architecture report). ADR-023's stages S1 to S5 keep their scope. The ADR-023 data, permissions and report pieces that S5b changes are listed in one place, "Amendments to ADR-023", with the reason for each.

It implements the "Proven moves" half of PRD v2 stage 5b (docs/15_prd_v2.md §5) for the question ADR-023 leaves open: *is this the right way to run this application, and what would it cost to run it another way?*

The founder decisions taken before review are under "Founder decisions recorded (15 Dec 2026)". The answers to Q8–Q17 are at the end, under "Decisions (15 Dec 2026)". Q15 moved the D2 reads from the resource role to the opt-in map role, and Q17 puts S5b in the Starter plan, against the recommendation (§10, "Starter volume").

## Context

ADR-023 gives every confirmed application:

- a provenance graph of its resources;
- its cost per resource for the last 30 days (`map_cost`, from CUR 2.0 `EffectiveCost`);
- four answers (live, down-time, data sensitivity, busiest time);
- a fixed catalogue of twelve moves (M1–M12) that change a resource **inside** its current deployment model;
- a deterministic planner, and a narrative the model writes only from an evidence pack (ADR-023 §10).

It does not say whether the deployment model fits the workload. Today a customer gets no advice on:

- an always-on Auto Scaling group that is idle 70% of the hours;
- Lambda functions that are busy every second of the day;
- an EKS cluster paying the extended-support fee;
- an App Runner service on a product AWS has closed to new customers.

AWS changed the options in 2026 (research files, judge-confirmed unless noted):

- **Lambda has several forms.** Event Functions (the classic function, renamed), Web Functions (Node.js only, five Regions), MicroVMs, and Lambda Managed Instances (EC2-backed, 15% management fee on CPU instance types).
- **The Lambda timeout is 30 minutes**, and 90 minutes for Managed Instances async and event-source-mapping invocations (quotas page). AWS's own "Fargate or Lambda?" guide (updated 21 Aug 2026) still says 15 minutes; the quotas page wins.
- **App Runner is closed to new customers.** AWS recommends ECS Express Mode, which has no charge of its own.
- **Managed capacity with fees.** ECS Managed Instances (14-day instance lifetime) and EKS Auto Mode (21-day node lifetime) add per-instance fees that EC2 discounts do not reduce.
- **EKS extended support** costs $0.60 per cluster-hour against $0.10 for standard, and is on by default.
- **Aurora serverless** can auto-pause at 0 ACU, with documented blockers.

**Evidence base.** Three research files and an independent judge, who checked 47 facts on 36 live pages: 43 confirmed, 0 wrong, 4 unsupported (rows 15, 24, 37, 41). The judge's corrections are binding:

- Lambda timeouts follow the quotas page.
- "Up to X%" figures are never point estimates.
- The GetMetricData plan fits 100,800 datapoints per call and the 396,000 datapoints-per-second quota.
- Unsupported prices are never hard-coded.
- Every "dangerous to rely on" item becomes a veto or confidence rule (§6.3).

Every number or limit below traces to those files, or is marked **to verify** with a real-account test (T11 and up, after ADR-023's T10) or a documentation check (DC1 and up). Numbers we chose are labelled **design parameter** or **our estimate**.

**Constraints.**

- PRD §9 rules out AI-written whole architectures, carrying out migrations, requiring traffic logs or tracing, and Kubernetes cost allocation beyond basic EKS visibility.
- ADR-023 Q2 ("no") forbids Lambda function configuration reads.
- EKS in-cluster scaling (HPA, Karpenter, Cluster Autoscaler) cannot be read through IAM.

**What the review changed.** It applied a "better, not bigger" ruling. Options and moves that S5b can never recommend were moved to a short "Known, not assessed in S5b" table, so they carry no freshness burden. The EKS-to-ECS re-platform move was cut as beyond "basic EKS visibility"; EKS extended-support detection stays.

---

## Decision summary

1. **Stage S5b: deployment-model recommendations.** Advisory only (MAP AC8). Fully deterministic. The model writes prose from the evidence pack (ADR-023 §10.4) and never chooses, ranks or prices.
2. **Template 2.2.0** adds the six founder-approved scaling-setting reads (D2) and the Q8, Q9 and Q16 reads to the opt-in **map** role (`CloudopticsMapReader`), not the resource role (Q15) (§1). *As built, these reads shipped in template 2.3.0 (X1, §1).*
   - The map role's Deny entry `lambda:GetFunction*` becomes exact action names, so `lambda:GetFunctionScalingConfig` can be allowed, and the Deny gains the §1.3 entries.
   - The resource role, which billing-only connections also have, gets nothing new.
3. **Workload profile** from CloudWatch `GetMetricData`:
   - tier H: 1-hour periods for up to 365 days;
   - tier F: 1-minute periods for 14 days, demand series only;
   - tier D: a daily 48-hour top-up of every tier-H query.

   The plan is packed so no call exceeds 100,800 datapoints or paginates. The customer's CloudWatch charge is priced from the Price List at run time and shown before the first run (§2).
4. **Deployment-option catalogue.** Versioned YAML validated by Pydantic. It holds only the options S5b can price or recommend. Rates always come from the Price List at run time. Options S5b cannot assess are listed in a short "Known, not assessed in S5b" table (§3).
5. **One capacity simulator prices everything** (§4):
   - the present deployment, the tuned present and every alternative;
   - break-even curves.

   The ±5% gate measures that simulator's error against the bill, so a re-platform comparison is only made when the simulator reproduces today's bill.
6. **Uncertainty and money in, money out** (§4):
   - Seeded Monte Carlo with common random numbers (P10/P50/P90; same facts give the same plan).
   - Break-even found by scanning a grid for sign changes and bisecting each one.
   - Payback including migration effort ("never" when the saving is not positive).
   - Held commitments applied with an hour-by-hour utilisation check, so a Savings Plan left partly unused counts as lost money.
7. **Stay and tune before re-platform.** M13–M23 change settings inside the current model. Re-platform moves (M24–M29, M31, M32, M35, M36) are measured against the tuned present (§5, §6).
8. **Hard-constraint vetoes** with three-valued logic, re-evaluated at every traffic level on the break-even grid. Two new optional answers: Q-A5 (replaceable) and Q-A6 (first-request delay) (§6).
9. **Daily drift check** on hourly data, with stable seeds and hysteresis (§7).
10. **Outside judges** (§8):
    - (a) price-the-present: ±5% for ≥ 90% of judged applications, with a minimum judged share and count so it cannot pass with too few;
    - (a2) a staging round trip that runs the same synthetic load on three deployments of one service (servers, Lambda and Fargate) and checks the predicted cost of the other two against their bills;
    - (b) back-test, reported, not gating;
    - (c) Compute Optimizer cross-check, reported;
    - (d) a property test proving no recommendation violates a veto.

    Pass is (a), (a2) and (d).
11. **Ten PR-sized stages**, S5b.1 to S5b.10 (§12).

## Founder decisions recorded (15 Dec 2026)

- **D1. New stage S5b** after S5. ADR-023 S1 continues unchanged.
- **D2. Template 2.2.0** adds these reads. D2 first placed them on the resource role; **Q15 moved them to the opt-in map role**, together with the Q8, Q9 and Q16 actions (§1.1):
  - `autoscaling:DescribeAutoScalingGroups`
  - `autoscaling:DescribePolicies`
  - `autoscaling:DescribeScheduledActions`
  - `autoscaling:DescribeWarmPool`
  - `application-autoscaling:DescribeScalableTargets`
  - `application-autoscaling:DescribeScalingPolicies`

  `autoscaling:DescribeLaunchConfigurations` stays excluded (user data).
- **D3. EKS in-cluster scaling** is not readable through IAM. EKS advice is metrics-only with lower confidence. "Kubernetes API read access" is a future question (Q12), not designed in.

---

## 1. Permissions: template 2.2.0

*As built (X1, proposed, BUILT; checked against main 31 Dec 2026).* Template 2.2.0 had already shipped the split cost data parameter (ADR-023) before S5b started, so the reads in this section shipped in **template 2.3.0**. The code checks for `SCALING_TEMPLATE_VERSION = "2.3.0"` (`apps/api/src/cloudoptics/connectors/aws.py:49`), the map role's `ScalingConfiguration` statement is in the published 2.3.0 template (`infra/cloudformation/published/cloudoptics-access.yaml:984`), and the customer is told to "update Cloudoptics access to 2.3.0" (`costmap/deploy/simulate.py:193`; the §11 rows, `costmap/deploy_couldnt_see.py:68`). `resource-role.yaml` is 1.2.0. Read every "2.2.0" that names these reads in §1 to §12 as 2.3.0. The "Decisions (15 Dec 2026)" keep 2.2.0, as decided that day. Since then the repository's `cloudoptics-access.yaml` has moved to 2.4.0 (one budgets read on the billing role, nothing for S5b; ADR-023 §2 says which version customers are sent).

### 1.1 Who receives these permissions: the map role (Q15)

All §1.2 additions go on the opt-in map role (`CloudopticsMapReader`, ADR-023 §2), in one new statement `Sid: ScalingConfiguration`. Only connections with the application map turned on grant them, and S5b runs only for those connections.

The resource role (`CloudopticsResourceReader`) is created for every connection, billing-only ones included (ADR-023 Q1). **It gets nothing new in 2.2.0**: no Allow and no Deny. A billing-only stack updated to 2.2.0 sees no permission change, so PRD AC1 ("billing-only stays the default") holds.

To allow `lambda:GetFunctionScalingConfig` (Q9), the map role's Deny entry `lambda:GetFunction*` is replaced by exact names (§1.3). The wildcard would otherwise also match that action, and an explicit Deny beats any Allow.

### 1.2 Additions

Access levels and "returns" come from the research IAM table (scaling-and-traffic §A5, from the Service Authorization Reference JSON). The judge confirmed the data-bearing rows. On 15 Dec 2026 every action below was checked again in the Service Authorization Reference JSON (`servicereference.us-east-1.amazonaws.com/v1/{lambda,autoscaling,application-autoscaling}/…json`): all exist, none is Write or Permissions management. All go on the map role (Q15).

| Action | Returns (what we keep) | Secrets or user data? | Status |
|---|---|---|---|
| `autoscaling:DescribeAutoScalingGroups` | Min, max and desired capacity, cooldown, default instance warmup, subnets, instances, launch template *reference*, mixed-instances policy, capacity rebalance, warm pool configuration, tags; 100 per page | No UserData field (API page and sample checked); tags kept under ADR-023 rules | Approved (D2) |
| `autoscaling:DescribePolicies` | Target tracking, step, simple and predictive policies | No | Approved (D2) |
| `autoscaling:DescribeScheduledActions` | Recurrence, time zone, min, max, desired | No | Approved (D2) |
| `autoscaling:DescribeWarmPool` | Pool state, min size, max prepared capacity | No | Approved (D2) |
| `application-autoscaling:DescribeScalableTargets` | Min and max for ECS services, DynamoDB, Aurora replicas, Lambda provisioned concurrency | No | Approved (D2) |
| `application-autoscaling:DescribeScalingPolicies` | Target tracking, step and predictive policies | No | Approved (D2) |
| `application-autoscaling:DescribeScheduledActions` | Scheduled scaling for those targets | No | Approved (Q8); response fields DC26 |
| `application-autoscaling:GetPredictiveScalingForecast` | Hourly forecast for ECS predictive scaling | No | Approved (Q8); response fields DC26 |
| `lambda:GetFunctionScalingConfig` | `MinExecutionEnvironments`, `MaxExecutionEnvironments` for Lambda Managed Instances | No | Approved (Q9); response fields DC27 |
| `autoscaling:DescribeScalingActivities` | Scaling history (launch and in-service times, cause text; free text with instance ids, no secrets per the research table) | No | Approved (Q16); response fields DC28 |

**Already granted, reused by S5b.**

- **2.0.4 resource role** (checked in `infra/cloudformation/cloudoptics-access.yaml` on this branch):
  - `ec2:DescribeInstances`, `ec2:DescribeInstanceTypes`, **`ec2:DescribeImages`** (AMI owner, used by V-CUSTOM-AMI, so that veto needs no new permission);
  - `rds:Describe*`, `elasticloadbalancing:Describe*`, `eks:DescribeCluster`, `eks:ListClusters`;
  - `cloudwatch:GetMetricData`, `cloudwatch:ListMetrics`, `compute-optimizer:Get*`.
- **2.1.0 map role** (ADR-023 §2): `ecs:DescribeServices`, `eks:DescribeNodegroup`, `dynamodb:DescribeTable`.

**EC2 predictive forecasts** are read as CloudWatch metrics (`AWS/AutoScaling` `PredictiveScalingLoadForecast` / `CapacityForecast`), so `autoscaling:GetPredictiveScalingForecast` is not requested.

### 1.3 Never called: the map role's Deny

2.2.0 extends the map role's Deny statement (ADR-023 §2). The resource role gets no Deny (§1.1).

- **Wildcard rule.** A wildcard Deny is allowed only where CI proves it matches no action the same role allows. That is why the map role's `lambda:GetFunction*` is **replaced** by exact names.
- **Exact Lambda names.** The Lambda Service Authorization Reference JSON (checked 15 Dec 2026, 160 actions) has exactly eight actions matching `GetFunction*`. The Deny lists seven of them by name, all except the allowed `GetFunctionScalingConfig`:
  - `lambda:GetFunction`
  - `lambda:GetFunctionCodeSigningConfig`
  - `lambda:GetFunctionConcurrency`
  - `lambda:GetFunctionConfiguration`
  - `lambda:GetFunctionEventInvokeConfig`
  - `lambda:GetFunctionRecursionConfig`
  - `lambda:GetFunctionUrlConfig`

  plus `lambda:ListFunctions` and `lambda:GetLayerVersion` (table below). A CI test reads a pinned copy of the Lambda reference JSON and fails if any `GetFunction*` action other than `GetFunctionScalingConfig` is not denied, so a new AWS action shows up as a failing test rather than a silent gap; the pinned copy is refreshed with the catalogue's quarterly check.
- **Wildcard check of the map role's Allows.** The map role has no wildcard Allows (ADR-023 CI guard), and the §1.2 additions are exact names. The only wildcard Deny left below is `ssm:GetParameter*`, which matches no map-role Allow. The map role is defined on the S1 branch and is not in this branch's template.
- **New entries.** Every row below that ADR-023's map-role Deny does not already list is added to it.

| Action | Why it is never called | Source |
|---|---|---|
| `autoscaling:DescribeLaunchConfigurations` | `UserData` (16 KB, base64) | API_LaunchConfiguration.html (judge row 27) |
| `ec2:DescribeLaunchTemplateVersions` | `userData` | API_ResponseLaunchTemplateData.html (row 26) |
| `ec2:DescribeInstanceAttribute` | `Attribute=userData` | API_DescribeInstanceAttribute.html |
| `ec2:GetLaunchTemplateData` | Likely user data; the judge said treat it as such | Judge §4 |
| `ecs:DescribeTaskDefinition` | Plaintext container `environment` | API_ContainerDefinition.html (row 28) |
| `ecs:DescribeTasks` | Task overrides can carry container `environment` values (DC25) | ECS API reference |
| `lambda:GetFunction` | `Environment.Variables` plus a 10-minute code download link | API_GetFunction.html (row 29) |
| `lambda:GetFunctionConfiguration`, `lambda:ListFunctions` | `Environment` variables; ADR-023 Q2 | API_FunctionConfiguration.html |
| `lambda:GetFunctionCodeSigningConfig`, `GetFunctionConcurrency`, `GetFunctionEventInvokeConfig`, `GetFunctionRecursionConfig`, `GetFunctionUrlConfig` | Function configuration S5b does not use; denied to keep ADR-023 Q2 ("no Lambda configuration reads") whole | Lambda Service Authorization Reference JSON (15 Dec 2026) |
| `lambda:GetLayerVersion` | `Content.Location`, a code download link (DC25) | Lambda API reference |
| `apprunner:DescribeService` | Runtime environment variables in the source configuration (DC25) | App Runner API reference |
| `amplify:GetApp` | App environment variables and basic-auth credentials (DC25) | Amplify API reference |
| `batch:DescribeJobDefinitions` | Container `environment` (DC25) | Batch API reference |
| `elasticbeanstalk:DescribeConfigurationSettings` | Option settings, including environment properties (DC25) | Beanstalk API reference |
| `lightsail:GetContainerServiceDeployments` | Container `environment` (DC25) | Lightsail API reference |
| `ssm:GetParameter*` | Parameter values, including SecureString | SSM API reference |
| `secretsmanager:GetSecretValue` | Secret values | Secrets Manager API reference |
| `logs:GetLogEvents`, `logs:FilterLogEvents`, `logs:StartQuery`, `logs:GetQueryResults` | Log content | SAR (research §A5) |
| `eks:AccessKubernetesApi` | Kubernetes objects; not designed in (D3, Q12) | list_amazonelastickubernetesservice.html |

The DC25 rows came from the review, not from the research files. **DC25** confirms each response field against its API reference before S5b.1 merges. A Deny on a field-free action is harmless, so the statements ship either way. `apigateway` stage GETs and `cloudfront:GetDistribution` stay excluded under ADR-023's map-role Deny.

### 1.4 Template, StackSet and CI

- **Versions.** `templateVersion: "2.2.0"` (includes 2.1.0). The change is to `MapRole` in `cloudoptics-access.yaml` and to the conditional map role in `resource-role.yaml`, so StackSet member accounts with the map on follow.
- **Statement layout.** All ten §1.2 actions (D2, Q8, Q9, Q16) go in one map-role statement, `Sid: ScalingConfiguration`. The map role's Deny changes as in §1.3.
- **CI** (the ADR-023 map-role test, `tests/test_cfn_map_role.py`, extended) checks:
  - the template copies match;
  - no Allow is matched by any Deny;
  - the Lambda exact-name test of §1.3 against the pinned Service Authorization Reference JSON;
  - every allowed action is in `docs/aws-map-permissions.md` with its Service Authorization Reference link;
  - every §1.3 action is denied;
  - the resource role and billing role are byte-for-byte the 2.0.4 policies (nothing new for billing-only connections).
- **Collector allow-list.** The ADR-023 botocore allow-list hook covers the new collectors.
- **Older templates.** Without 2.2.0 on the map role, scaling settings are "couldn't check" and only moves that need none run.

---

## 2. Workload profile

### 2.1 Unit of analysis

A **workload** is one compute component of a confirmed application, together with its front door and its data stores. Workloads are derived from the ADR-023 graph by `costmap.build`.

| Kind | Graph source | Front door | Notes |
|---|---|---|---|
| `asg` | `asg` group and its instances | ALB/NLB target groups | Scaling settings from §1.2 |
| `ec2_set` | Instances not in an ASG | Target groups or none | Single instances flagged |
| `ecs_service` | `ecs_service` | `loadBalancers` | Fargate, EC2 or Managed Instances |
| `eks_cluster` | `eks_cluster`, `eks_nodegroup` | Target groups | Metrics-only (D3); only M22 applies |
| `lambda_fn` | Function ARN from the bill, tags, event source mappings, Resource Explorer | ALB Lambda target, API Gateway, function URL (bill) | Memory derived from the bill (§2.6) |
| `apprunner_svc` | Bill only | Built in | M31 |
| `static_site` | S3 bucket with internet egress on the bill, or an Amplify app on the bill | CloudFront (bill) | M32 |
| `db` | RDS, Aurora, DynamoDB | | M23, M35, M36 |

**Shared resources** keep their ADR-023 allocated share. An alternative changes only the workload's own nodes; that is stated in every comparison.

### 2.2 Metrics read

The tiers:

- **H:** 3,600-second period, up to 365 days (inside the 455-day 1-hour retention).
- **F:** 60-second period, 14 days (inside the 15-day 1-minute retention).
- **D:** every tier-H query again for the last 48 hours, daily (§7).

Each statistic is one `MetricDataQuery`.

| Component | Namespace | Metric | Dimensions | Statistics | Tiers |
|---|---|---|---|---|---|
| ALB | `AWS/ApplicationELB` | `RequestCount` | `LoadBalancer` | Sum | H, F |
| ALB | `AWS/ApplicationELB` | `RequestCount` | `LoadBalancer`, `TargetGroup` | Sum | H |
| ALB | `AWS/ApplicationELB` | `TargetResponseTime` | `LoadBalancer` (+`TargetGroup`) | Average, p95, p99, Maximum | H |
| ALB | `AWS/ApplicationELB` | `ActiveConnectionCount`; `NewConnectionCount` (DC14) | `LoadBalancer` | Sum | H |
| ALB | `AWS/ApplicationELB` | `ProcessedBytes`; `ConsumedLCUs` | `LoadBalancer` | Sum | H |
| ALB | `AWS/ApplicationELB` | `HealthyHostCount` | `LoadBalancer`, `TargetGroup` | Average, Minimum | H |
| NLB | `AWS/NetworkELB` | `ActiveFlowCount`, `NewFlowCount`, `ProcessedBytes` | `LoadBalancer` | Average and Max; Sum; Sum | H |
| API GW REST | `AWS/ApiGateway` | `Count`; `IntegrationLatency` | `ApiName`, `Stage` | Sum; p99, Maximum | H (`Count` also F) |
| API GW HTTP | namespace DC14 | `Count`, `IntegrationLatency` | `ApiId`, `Stage` | Sum; p99, Maximum | H (`Count` also F) |
| CloudFront | `AWS/CloudFront` (us-east-1, `Region=Global`) | `Requests`, `BytesDownloaded` | `DistributionId` (from the bill) | Sum | H |
| EC2 | `AWS/EC2` | `CPUUtilization` | `AutoScalingGroupName` or `InstanceId` | Average, Maximum | H (Average also F for ASGs) |
| EC2 | `AWS/EC2` | `NetworkOut` | as above | Sum | H |
| EC2 memory | `CWAgent` (only if `ListMetrics` finds it) | `mem_used_percent` | `InstanceId` or appended ASG dimension | Average, Maximum | H |
| ASG | `AWS/AutoScaling` | `GroupInServiceInstances` (group metrics must be enabled; free) | `AutoScalingGroupName` | Average, Maximum | H |
| ASG (back-test, #180 round 4 N4) | `AWS/AutoScaling` | `GroupTotalInstances`, `GroupStandbyInstances`, `GroupAndWarmPoolTotalCapacity` (group metrics must be enabled; the last is published only with a warm pool, so it is refreshed daily only for a group whose settings show a pool now or weren't read, and weekly otherwise: tier D on the tier-F day, from where its series ends; judges follow-up A/C) | `AutoScalingGroupName` | Maximum | H |
| ASG | `AWS/AutoScaling` | `PredictiveScalingLoadForecast` | `AutoScalingGroupName`, `PolicyName`, `PairIndex` | Average | H (if a predictive policy exists) |
| ECS | `AWS/ECS` | `CPUUtilization`, `MemoryUtilization` | `ClusterName`, `ServiceName` | Average, Maximum | H |
| ECS (if enabled) | `ECS/ContainerInsights` | `RunningTaskCount`, `CpuReserved`, `MemoryReserved` | `ClusterName`, `ServiceName` | Average, Maximum | H |
| Lambda | `AWS/Lambda` | `Invocations`; `Duration`; `ConcurrentExecutions`; `Throttles`; `ProvisionedConcurrencyUtilization` | `FunctionName` (DC14) | Sum; Average, p99, Maximum, Sum; Maximum; Sum; Maximum | H (`Invocations` and `ConcurrentExecutions` also F) |
| SQS | `AWS/SQS` | `NumberOfMessagesSent`; `ApproximateNumberOfMessagesVisible`, `ApproximateAgeOfOldestMessage` | `QueueName` | Sum; Maximum | H (`Sent` also F) |
| RDS | `AWS/RDS` | `CPUUtilization`; `DatabaseConnections`; `FreeableMemory`; `ReadIOPS`, `WriteIOPS` | `DBInstanceIdentifier` | Average, Maximum; Minimum, Maximum; Minimum; Average | H |
| Aurora | `AWS/RDS` | `ServerlessDatabaseCapacity` | `DBClusterIdentifier` | Average, Maximum | H |
| DynamoDB | `AWS/DynamoDB` (as ADR-023 §10.1; DC14) | `ConsumedReadCapacityUnits`, `ConsumedWriteCapacityUnits`; `Provisioned…CapacityUnits`; `ThrottledRequests` | `TableName` | Sum; Average; Sum | H (consumed also F) |

**What a missing data point means.**

- **Zero traffic:** ALB without requests, inactive SQS queues and ECS with no running tasks do not report.
- **Couldn't check:** for utilisation metrics, a missing point means couldn't check, unless the snapshot shows the resource stopped.
- **Never requested from the customer:** memory, per-task and per-pod metrics exist only if the customer installed the agent or enabled Container Insights. We never ask them to (it costs them money).

### 2.3 Query plan

Limits, judge-confirmed:

- 500 metrics per call;
- `MaxDatapoints` default 100,800;
- 500 requests per second per Region;
- **396,000 datapoints per second** for data older than 3 hours;
- retention: 1-minute data 15 days, 5-minute 63 days, 1-hour 455 days.

| Tier | Period | Window | Datapoints per query | Queries per call |
|---|---|---|---|---|
| H | 3,600 s | min(365 d, resource age) | ≤ 8,760 | 11 |
| F | 60 s | 14 d | 20,160 | 5 |
| D | 3,600 s | last 48 h | 48 | 500 |

**How calls are built.**

- Queries are grouped by tier and packed first-fit with Σ datapoints ≤ 100,800 and ≤ 500 queries per call.
- No call relies on `NextToken`. A property test asserts it for any generated plan; T12 confirms it on a real account.
- **Rate.** ≤ 3 calls per second per account and Region (302,400 datapoints per second, under the quota), via a token bucket per `AssumedSession` and Region (standards S5–S7). Whether the datapoint quota is per account or per account and Region is DC12; 3 calls per second is safe either way.

**Customer cost.** GetMetricData is never free (judge row 24).

- The rate per metric requested is read at run time from the CloudWatch Price List offer (usage type pinned by T17; not hard-coded, DC2).
- The cost per profile is stored with the profile.
- **Worked example (one typical application).** One ALB with two target groups, one ASG, one RDS instance, one SQS queue and one Lambda function:

  | | Queries | Calls |
  |---|---|---|
  | First build | 39 (34 in tier H, 5 in tier F) | 5 |
  | Each day (tier D re-reads all 34 tier-H queries) | 34 | 1 |
  | Each week (tier F refreshed) | 5 | 1 |
  | A month | about 34 × 30 + 5 × 4.3 + 39 ≈ 1,080 | |

- At the rate the research read from the 11 Dec 2026 Price List ($0.01 per 1,000 metrics, unconfirmed by the judge), a month is about $0.011 per application. The product shows the run-time figure.
- **Shown before the first run (Q14).** The opt-in dialog shows the exact figure computed from the customer's actual query plan and the run-time Price List rate, together with the monthly read limit below. S5b does not run until the customer accepts it. The "How it runs" screen shows the month's actual figure.
- **Monthly read limit (Q17, design parameter).** S5b is in the Starter plan, so many more connections run it. Each connection has a monthly cap on metrics requested, stored in `map_cw_budget` (§9). It is set at opt-in to the planned monthly count plus a margin, and admins can raise it. The planner checks the remaining budget before each call; when a call would exceed it, tier D and tier F reads pause for the rest of the month, the last profile stays readable, and the screen says "Paused: this month's CloudWatch read limit is reached". First builds count against the same cap. *The accepted cap is never raised by the job (judges follow-up A, 22 Dec 2026):* it is the admin's accepted CloudWatch spend, carried from month to month. When the plan as it stands needs more (`cap_for` of its monthly count above the carried cap: applications confirmed since, or reads added later such as the back-test's group counts), the back-test-only Auto Scaling group counts are left out first; the profiles keep their reads and those back-test months are not compared (fail closed). The month is marked (`map_cw_budget.counts_skipped`, migration 0070), so the back-test gives its own reason, `counts_over_limit` ("raise the read limit"), not `instances_unseen` ("turn on group metrics"), when a count series wasn't read for some hour of a marked month; a series read but without points stays `instances_unseen`. Until an admin raises the limit (the opt-in panel's "raise the limit") nothing prompts them: there is no re-acceptance flow yet.
- **Workloads per connection (design parameter).** A ceiling on workloads profiled per connection keeps one large account from filling the queue. Workloads beyond it, ranked by monthly cost, are listed as "couldn't check: over the profiling limit".

### 2.4 Derived features

These are computed in pure Python from stored series and frozen into the evidence pack as `F-profile-<workload>-<feature>`.

- **Demand `r(t)`:** the front-door count; SQS messages sent for queue consumers; invocations for Lambda.
- **Time zone:** the busiest-time answer's zone, else UTC.
- **Tier-F features** are refreshed weekly. Drift (§7) holds them at their last value.
- **Counts start where their resource is known to exist (YEAR-DEMAND, 1 Jan 2027; review round 1 S2).** A count CloudWatch publishes only when non-zero (requests, messages, invocations, concurrent executions, running tasks) reads a missing hour as zero, but only from the hour its resource is known to exist: the first point of any stored series of the same resource (`features.exists_from`: the same account, Region and namespace, with all of the count's dimensions), the oldest over the series read together (`features.first_hour`, so an older and a newer target group start at the older). No collector stores when a load balancer, target group, function or Container Insights started, so those series are read a year back and stored from the read's start with no point before the resource existed; before the resource is known, the hours are unknown, never zero (a queue's, ECS service's or REST API's creation time, where the map has it, bounds its series: DEMAND-RECREATE below). Some series of a resource are reported whether or not anything flows, and they show it existed: an ALB's `ConsumedLCUs` ("Reporting criteria: Always reported"), a target group's `HealthyHostCount` ("Reported if there are registered targets"), an SQS queue's depth and age ("Reported if the queue is active"). A quiet door or queue that existed therefore reads zeros before its first request or message, not unknown. **Where a resource has no such series, the count's own first point is the best CloudWatch gives and the hours before it stay unknown:** API Gateway, CloudFront and Lambda (their metrics come with requests or invocations), Container Insights (no point before it is on), a target group with no registered targets, and a target group newer than its load balancer (the load balancer's series do not show that a target group existed; where the map shows the load balancer serves only that group, its own requests stand in: DEMAND-TG-SWAP below). One rule in one place (`features.parsed`, `first_hour`, `hourly`) serves every reader: the features below; the minutes (their own resource's start, taken from its hourly series too because minutes are kept only 15 days: a load balancer's minutes start with the load balancer, never with a newer target group); the calibration (§2.5); judge (c)'s 28-day window change (§8); the report's demand series (§4.5.1); and the back-test's year (§8). With no point at all in the read and nothing else of the resource stored, the workload's first seen stands (a door with no request in the whole read, a function never invoked), as before; the back-test's year is the one exception (§8 (b)). A door newer than the compute therefore no longer shows phantom idle hours (`zero_hour_share`, which M25-M28 detect on), a phantom upward `trend_month_pct`, or a month's requests understated. The `spiky_worker` fixture shows both sides: its queue's depth has points from the first hour, so the queue's first two hours are zero messages; its function has no series before its first invocation at 02:00, so its concurrency is read over 670 of the 672 hours.
- **A load balancer stands in for its one target group (DEMAND-TG-SWAP, 1 Jan 2027).** A door's demand is its target group's `RequestCount`; a target group replaced under an older load balancer has no point before it existed, so those hours are unknown (the direction rule above stays: the load balancer's series never show that a target group existed). The load balancer's own `RequestCount` is reported at the dimension `LoadBalancer` and the group's at `LoadBalancer, TargetGroup`, and it "is only incremented for requests where the load balancer node was able to choose a target" (ALB CloudWatch metrics). So **the load balancer stands in for the group, for the hours before the group's first request (its first `RequestCount` point above zero) and never after, exactly when the map shows the load balancer forwards to that one target group only** (`plan.sole_groups`): the snapshot read the load balancer's Region in full (`plan.elb_read_regions`: `DescribeLoadBalancers`, `DescribeListeners`, `DescribeRules` and `DescribeTargetGroups` all "ok" in its coverage, so a lost rule page never hides a second group; review round 1 N1); the map has at least one listener of the load balancer; every one of its listeners has its default rule in the map (DescribeRules "includes the default rule", so a listener whose rules were not read fails this); the target groups named by every forward action of the listeners' default actions and of every rule, together with every target group whose `LoadBalancerArns` names the load balancer, are exactly one; and that group is the only one of the load balancer's groups the profile reads (`features._stand_ins`). Redirect and fixed-response actions choose no target, so their requests are not in `RequestCount` (they are `HTTP_Redirect_Count` and `HTTP_Fixed_Response_Count`) and do not break it; an `authenticate-*` action before a forward is part of that forward path. Every other case stays unknown: two target groups (a rule to another group, a weighted forward to two, another group naming the load balancer), a forward that names no group, a group the map does not name, no listener in the map, a listener whose rules were not read, or a load balancer call that was not read in full. The stand-in ends at the group's first request, not where the group is known to exist: a group's `HealthyHostCount` is "Reported if there are registered targets", so a blue/green group exists from its registration, and until the listener switches to it the load balancer's requests are the old group's, the same app's; the group's quiet hours in between read zero and add nothing (review round 1 T1). **Which readers use it, and which way it errs** (review round 1 T2). The map is today's layout only (it keeps the last three snapshots, a few days, so a layout from before a swap is not known, and the stand-in is not bounded by it): a load balancer that served another application's target group in those hours, since dropped, is not seen, and the stand-in then holds that application's requests too, so it can only be too high. The profile's features, the report's demand series and the back-test's year read it (`demand_parts`): too many requests make the month busier and a move dearer, the conservative side. **The calibration never reads it** (`demand_parts(stand_in=False)`): too many requests against the same CPU make the CPU per request too low (in the review's case b = 0.014 against 0.5, the projection 60% under), the unsafe side for sizing, so the line is fitted on the group's own hours only, and a group with fewer than 72 of them calibrates exactly as a new group with no map. The minutes are unchanged (they are the load balancer's already). Sources, read 1 Jan 2027: https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/application/listener-update-rules.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/application/rule-action-types.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_DescribeRules.html, https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_TargetGroup.html.
- **Hours before a resource was created are unknown (DEMAND-RECREATE, 1 Jan 2027).** "CloudWatch treats each unique combination of dimensions as a separate metric", so a queue, ECS service or REST API deleted and made again under the same name continues the old one's series, and the gap between them read as zero traffic. Where AWS gives the resource's creation time, the collectors keep it from the calls they already make (no new call): SQS `GetQueueAttributes` `CreatedTimestamp` ("the time when the queue was created in seconds (epoch time)", asked for with `QueueArn` and `RedrivePolicy` in the same one call per queue), ECS `DescribeServices` `createdAt` ("The Unix timestamp for the time when the service was created") and API Gateway `GetRestApis` `createdDate` ("The timestamp when the API was created"). Every series the plan reads for that resource (`plan.born_of`) then starts at the first whole hour at or after the creation, and its counts are known to exist from there (`features.parsed`): the hours before it are unknown, never zero and never the predecessor's (keeping the predecessor's busy hours while its quiet hours are unknown would bias every mean upwards). **Not an ECS service's Container Insights series** (review round 1 E1): Container Insights is turned on for the cluster, not with the service, and "Metrics do not appear before Container Insights has been set up completely" (CloudWatch User Guide, Amazon ECS Container Insights metrics, read 1 Jan 2027). So the plan gives them no creation time, and a Container Insights count is known only from the later of the service's creation and its own first point (`features._known_from`, also where a caller hands it the creation): a service a year old whose Container Insights was turned on 10 days ago has 240 hours of running tasks, not 1,200 hours of zero tasks before them. With no point of its own at all it is never known (`features._zero_from`): a series read with nothing in it is unknown hour by hour, and the words say Container Insights is off (before, with or without the map, it read as zero tasks from the workload's first seen and the line came out a = b = 0). A same-name predecessor's Container Insights points are therefore not cut; the calibration fits only hours with the service's own `AWS/ECS` CPU, which are cut, so they never enter the line. The map's creation time of a target group's series is not used (they are planned on the load balancer, whose creation is not the group's), nor an instance's `LaunchTime` (it changes at each start). Lambda gives no creation time: `GetFunction` and `ListFunctions` return `LastModified`, "The date and time that the function was last updated", which an update moves; the collectors call neither (they return environment variables), so a recreated function's gap still reads as zero from the function's first point, as before. HTTP APIs' `createdDate` (`GetApis`) is left for now: their metrics are keyed by `ApiId`, which a recreated API never shares. A map with no creation time (a snapshot from before this change) reads exactly as before; the next map refresh keeps the times. Sources, read 1 Jan 2027: https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_GetQueueAttributes.html, https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_CreateQueue.html, https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_DescribeServices.html, https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_Service.html, https://docs.aws.amazon.com/apigateway/latest/api/API_GetRestApis.html, https://docs.aws.amazon.com/apigateway/latest/api/API_RestApi.html, https://docs.aws.amazon.com/lambda/latest/api/API_GetFunction.html, https://docs.aws.amazon.com/lambda/latest/api/API_FunctionConfiguration.html.

| Feature | Definition | Window |
|---|---|---|
| `req_month` | Σ r over the last 30 complete days | H |
| `rate_p50_m`, `rate_p95_m`, `rate_p99_m`, `rate_max_m` | Per-minute rate percentiles | F |
| `rate_mean_h`, `rate_p99_h`, `peak_to_mean_h` | Hourly mean, 99th percentile, their ratio | H, 28 d |
| `peak_to_mean_m` | Max minute rate ÷ mean minute rate | F |
| `latency_avg_s`, `latency_p95_s`, `latency_p99_s`, `latency_max_s` | From `TargetResponseTime`, `IntegrationLatency` or Lambda `Duration`; hourly percentiles combined by maximum (conservative) | H, 28 d |
| `diurnal[24]`, `weekly[168]`, `diurnal_amplitude`, `weekend_ratio` | Shape vectors normalised by the mean | H |
| `zero_hour_share`, `quiet_hour_share` | Share of hours with r = 0; with r < 5% of mean (5% is a design parameter) | H, 28 d |
| `burst_cv_m`, `ramp_5m_p99` | Coefficient of variation of the minute rate; 99th percentile of 5-minute relative increase above the median | F |
| `concurrency_mean`, `concurrency_p99` | Little's law per hour, `(r_h / 3600) × latency_avg_s` (AWS: "Concurrency = (average requests per second) * (average request duration in seconds)"). For Lambda, `ConcurrentExecutions` Maximum | H |
| `busy_share` | `concurrency_mean / concurrency_p99` | H, 28 d |
| `cpu_avg`, `cpu_p95`, `headroom_p95` | Fleet CPU | H, 28 d |
| `units_h` | Observed capacity in service per hour (used **only** to fit the calibration, §2.5) | H |
| `floor_util` | Simulated units needed at the 5th-percentile hour ÷ configured minimum | H |
| `queue_age_max_s`, `queue_depth_p95` | SQS | H |
| `bytes_per_req_avg` | `ProcessedBytes / RequestCount` | H |
| `conn_lifetime_est_s` | Mean concurrent connections ÷ new connections per second (T16, DC14) | H |
| `trend_month_pct` | Slope of weekly totals over 12 weeks | H |
| `history_days`, `coverage_share` | Data present | all |

**Static facts** joined from the snapshot and the Price List:

- `vcpu`, `memory_gib`;
- `platform`, `arch`, `gpu_family`;
- `nonroot_volumes`, `single_instance`;
- `ami_owner` (`ec2:DescribeImages`);
- ALB `idle_timeout_s`, `lb_scheme`, `nlb_present`, `apigw_websocket_on_bill`;
- `region`, `eks_version`, `rds_proxy_attached`.

### 2.5 Calibration

Fitted on the last 28 days of tier H:

```
vcpu_seconds_used_h = cpu_avg_h/100 × units_h × vcpu_per_unit × 3600
vcpu_seconds_used_h ≈ a + b × r_h        (ordinary least squares; R², se(b) stored)
```

- `b` is the vCPU-seconds per request. It describes the **work**, independent of how capacity was provisioned.
- Observed `units_h` enters only here, as the amount of capacity the CPU percentage refers to.
- R² < 0.5 (design parameter) caps re-platform moves at confidence low.
- Hours before the demand's door is known to exist, or before the capacity count's (Container Insights turned on later), are not complete hours and are not fitted (§2.4, YEAR-DEMAND): fitted as zero requests, or zero tasks, at the CPU the compute ran then, they pulled `b` towards 0 (a door 10 days old behind a year-old group gave a = 7,733 and b = 0.002 for a true 360 and 0.2).
- **Why there is no line (CALIB-REASON, 1 Jan 2027).** The re-platform options that need the line say why it is missing, in words that name what clears it (`calibrate.calibration_with_reason`, stored as the profile's `calibration_missing`, mapped by `replatform._early`): an ECS service whose own `AWS/ECS` CPU began less than 72 hours ago (`service_new`: a new service, or one made again under the same name; whatever its cluster's Container Insights, review round 1 E2); one with 72 hours of its own CPU in the 28 days and no Container Insights `RunningTaskCount` (`container_insights_off`: tasks ran, and "The metrics only reflect the resources with running tasks", so Container Insights is off for its cluster; the words give the console path "Update cluster, Monitoring, Use Container Insights" and say AWS charges for most of its metrics); one with 72 hours of its own CPU and fewer of `RunningTaskCount` (`container_insights_new`: clears once 72 hours are in); and an Auto Scaling group with no `GroupInServiceInstances` (`capacity_history`: group metrics collection off, the words that already name that fix). Every other refusal (short traffic, no demand series, an unknown size, a service older than 72 hours with fewer hours of CPU) keeps "less than 28 days of this app's traffic", as does a profile stored before the field. With the size unknown no reason is given: turning the count on would not give a line. Sources, read 1 Jan 2027: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/update-cluster-v2.html ("expand Monitoring, and then turn on Use Container Insights"), https://docs.aws.amazon.com/AmazonECS/latest/developerguide/cloudwatch-container-insights.html ("you aren't billed for the RunningTaskCount metric ... Other metrics collected by CloudWatch Container Insights are charged as custom metrics"), https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/deploy-container-insights-ECS-cluster.html, https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Container-Insights-metrics-ECS.html.

### 2.6 Lambda without reading configuration

- **Memory:** billed GB-seconds ÷ (Σ `Duration` Sum ÷ 1000) over the same 30 days. **T14** checks it against the console. Until T14 passes, Lambda-derived savings are capped at confidence medium.
- **Architecture:** from the bill usage type (ADR-023 T5).
- **Provisioned concurrency:** from the bill and `ProvisionedConcurrencyUtilization`.
- **Runtime:** couldn't check.

### 2.7 EKS (metrics-only, D3)

- **Read:** node CPU, node-group scaling settings, and the cluster fee and extended-support usage on the bill (T19).
- **Couldn't check:** HPA, Karpenter and Cluster Autoscaler.
- **Only move:** M22 (leave extended support), which is bill-based. Every other EKS change is outside S5b ("basic EKS visibility", PRD §9).

---

## 3. Deployment-option catalogue

### 3.1 Files and schema

- **Files.** `apps/api/src/cloudoptics/costmap/options/*.yaml`, loaded by `costmap/options/schema.py` (Pydantic v2, `extra="forbid"`).
- **Version.** `options_version` is stored on every report.
- **Expressions.** Predicates and cost terms use one small expression language, run by a whitelisted AST evaluator. It allows comparisons, `and`/`or`/`not`, `in`, `min`/`max`/`ceil`, arithmetic, literals and declared fact names. It has no calls and no I/O.
- **Unknowns.** Evaluation is three-valued (Kleene): a fact we couldn't check is `unknown`.

```yaml
id: ecs_fargate
title: Amazon ECS on AWS Fargate
family: compute            # compute | front_door | static | data | component
status: open               # open | no_new_features | closed_to_new_customers
role: [present, target]    # present: can price today's deployment; target: can be recommended
variants: [x86_64, arm64]
drivers:
  - {name: vcpu_seconds, unit: vCPU-s}
  - {name: mem_gb_seconds, unit: GB-s}
  - {name: eph_storage_gb_seconds_over_20, unit: GB-s}
cost:                      # Σ quantity × price(price_ref) × factor
  - {driver: vcpu_seconds, price_ref: {service: AmazonECS, filters: {usagetype_suffix: Fargate-vCPU-Hours:perCPU, arch: $variant}, unit_convert: per_hour_to_per_second}, factor: 1}
  - {driver: mem_gb_seconds, price_ref: {service: AmazonECS, filters: {usagetype_suffix: Fargate-GB-Hours, arch: $variant}, unit_convert: per_hour_to_per_second}, factor: 1}
  - {driver: eph_storage_gb_seconds_over_20, price_ref: {service: AmazonECS, filters: {usagetype_suffix: Fargate-EphemeralStorage-GB-Hours}, unit_convert: per_hour_to_per_second}, factor: 1}
billing_rules:
  - {rule: per_second_min_60s, source: fargate_pricing}
idle_cost: {kind: computed, note: "min tasks × task size × hours"}
discounts: {commitment_portability: [compute_savings_plan]}
limits:
  - {veto: V-GPU, when: "node.gpu_family", on_unknown: block}
  - {veto: V-FARGATE-SIZE, when: "workload.unit_vcpu > 32 or workload.unit_memory_gib > 244", on_unknown: caveat}
  - {veto: V-WINDOWS-ARM, when: "node.platform == 'windows' and variant == 'arm64'", on_unknown: block}
fits:
  - {text: "Fargate is ideal for long-running applications, microservices, or batch processing.", source: fargate_or_lambda}
not_fits:
  - {text: "GPU workloads (gpu is not valid in Fargate tasks)", source: fargate_task_defs}
ops_burden: {level: low, reason: "No instances to patch or scale"}   # display only (§3.3)
migration:                 # our estimates, engineer-days [min, mode, max]; §3.5
  - {from: asg, effort_days: [5, 10, 20], dual_run_days: [2, 7], basis: estimate}
required_facts: [profile.rate_mean_h, calib.b, node.platform, node.gpu_family]
confidence_rules:
  - {cap: low, when: "calib.r2 < 0.5"}
regions: {rule: price_list_presence}
sources:
  - {key: fargate_pricing, url: "https://aws.amazon.com/fargate/pricing/", retrieved: 2026-12-15, quote: "Pricing is calculated per second with a 1-minute minimum."}
  - {key: fargate_task_defs, url: "https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html", retrieved: 2026-12-15, quote: "32768 (32 vCPU) | 60 GB, 120 GB, 244 GB | Linux"}
  - {key: fargate_or_lambda, url: "https://docs.aws.amazon.com/decision-guides/latest/decision-guides/fargate-or-lambda.html", retrieved: 2026-12-15, quote: "Fargate is ideal for long-running applications, microservices, or batch processing."}
verified_at: 2026-12-15
```

Usage-type suffixes and filter keys are illustrative. T17 pins them through `GetAttributeValues`.

**Pydantic rules (load and CI).**

- **Status.** `status` is in the enum. A closed option names `existing_customers` and `successor`.
- **Prices.** Every cost term has a `price_ref` or is `unpriced: <reason>`. An `unpriced` option may have `role: [present]` (priced from the bill only) but never `target`. **There is no numeric price field anywhere in the schema.**
- **Factors.** A `factor` ≠ 1 must appear as a percentage or ratio in one of the entry's source quotes (LMI 0.15 against "15% for CPU instance types").
- **Claims.** "Up to X%" text may appear only in `claims`, which the formula grammar cannot reference.
- **Vetoes.** Every `limits[].veto` exists in `vetoes.yaml` and declares `on_unknown`.
- **Facts.** Every referenced fact is in `facts.yaml`.
- **Sources.** Non-empty, with URL, date and a quote of ≤ 25 words; each URL is in this ADR's Sources section. `verified_at` is ≤ 120 days old (§3.6).

### 3.2 Pricing at run time

- **Resolver.** `price_ref`s are resolved per Region through the Price List Query API from **our** account (ADR-023 §10.1). They are cached in `price_catalog` with `version`, `publicationDate` and `effectiveDate`.
- **Tiers.** Tiered prices are applied at the account's current monthly position from the bill (AWS tiers Lambda "per architecture, region, and account").
- **Couldn't price.** A reference that resolves to zero or several SKUs makes the option couldn't price for that Region.
- **Free tiers** are excluded on both sides of every comparison (how they show in FOCUS `ListCost` is T13).
- **Availability.** An option is available in a Region if all its references resolve there.
- **EC2 Spot prices** are not in the Price List. They are read from our account with `ec2:DescribeSpotPriceHistory`, mapped by Availability Zone ID (T24).
- **One version for every caller of a (service, Region)** (PRICE-GROUP, 26 Dec 2026; found in the #227 and #233 reviews). The cache is shared by S5b, the architecture moves (ADR-023) and the region planner (ADR-035), each fetching its own refs, and the card reads one Price List version per (service, Region). Before, a narrow fetch that came back in a newer version switched the group, and every other caller's usage types, cached only under the old version, stopped pricing until that caller fetched them again. Now `price_source.refresh_prices` makes a switch cover every ref recorded as fetched in full under the current version (`aws_price_listed`, migration 0088): the write's transaction finds the ones this call has not fetched, ends, fetches them with no transaction or lock held (ADR-029 §8; never under the group's advisory lock), and starts again, at most `MAX_WIDEN_ROUNDS` (3) times. If a widened fetch fails in a way that passes (a throttle, AWS unreachable) or answers in another version, the switch is refused: nothing is written, the old version stays current for every caller, and the group is reported failed (the AWS error code or `mixed_versions`). If the rounds run out because our own writers keep recording refs, the switch is refused as `group_busy`: not a miss, so the report says "price not cached yet" and the next run asks again (review #239 N2, 31 Dec 2026; it used to be `partial_version`, which the report words as "AWS is publishing new prices"). A widened ref that AWS no longer lists comes back empty and does not hold the group (that is AWS's answer under the new version; holding the group would leave every caller's prices to go stale); it is reported as `no_product`. Nor does a widened ref whose fetch fails the same way every time (a malformed document, a price that is not a number, the page cap; review #239 S2): it is logged and reported (`RefreshResult.unfetched`), it keeps its record under the old version, so later switches do not fetch it again, and its callers read it as couldn't price (unknown, never zero) until their own fetch of it succeeds. A listed ref is rebuilt from `filters_key`, which is `ref_key`'s JSON of the ref's filters, checked by working the key out again: no migration. Rows cached before 0088 recorded no ref and are not covered; S5b's daily missing-refs run fetches them again.
- **Which version is current** (review #239 S1, 31 Dec 2026). The card reads, per (service, Region), the newest version AWS published: the latest `publicationDate` ("The date and time in UTC format when a service price list file was published"), then the greatest `version` ("Each time a new file is published, it contains a new version number"). AWS writes the version as the publication time in digits (its examples pair `20150409022205` with `2015-04-09T02:22:05Z`, and every file we read does the same), so the two agree, versions compare as strings, and the version breaks a tie if AWS publishes the same `publicationDate` under a new version string. Before, the card read the version with the newest `fetched_at`, which is a run's start, so a long run that reached a group late could leave the card on the old version while the listed records named the new one, and the next switch covered nothing. Now a fetch older than the current version by either key writes nothing (`stale_version`, not a miss: the next fetch gets the newer one), and a listed record never moves back (`RECORD_LISTED`), so the card and the listed records name the same version (`costmap/price_source.py`, `CURRENT_RATES`, `CURRENT_SKUS`, `_older`). If AWS ever moved `current` ("the latest version of the price list files") back to an older version, the group keeps the newer one and reports `stale_version` until AWS publishes again; its rows then go stale and read as couldn't price, never mixed.
- **How much one switch can fetch** (review #239 N1, 31 Dec 2026). A widen fetches every ref listed under the current version that the caller did not ask for, paced by the GetProducts bucket (10, refilled at 5 a second, per account and Region), so N refs take about (N − 10) / 5 seconds. A planner or moves ref is one page: the EC2 eu-west-2 offer (version 20261229175456, read by the reviewer 31 Dec 2026) lists at most 22 products per usage type, under `MaxResults` 100. At pilot scale (5 workspaces of up to 50 lines, 47 S5b refs, at most 40 moves refs) a group lists about 300 refs at most: about a minute. The worst case, every one of the offer's 6,166 EC2 usage types listed, is about 6,166 calls, about 20 minutes: past the 15-minute deadlines of `location.prices` and `pricing.missing_refs`, and most of the 30 minutes `catalogue.verify_prices` has for every group (`platform/jobs.py`, `TASK_TIMEOUTS`); `costmap.arch_prices` has 5 minutes, about 1,500 refs. A job stopped at its deadline writes nothing for the group (the switch is all or nothing), and a `location.prices` ask stopped that way is remembered (`cancelled`), so it waits out the one-hour cooldown instead of repeating the fetch (`location/jobs.py`). Concurrent jobs share AWS's bucket, so one can be throttled: the switch is then refused with the error code and tried again later. The two follow-ups this named are built (next item).
- **Bounded widening** (PRICES-2, #239 follow-up n2, 31 Dec 2026). Each listed ref records when a caller last fetched it itself (`aws_price_listed.asked_at`, migration 0098); a switch widening it moves its version, never `asked_at`. A switch widens only refs asked for in the last `LISTED_ASKED_DAYS` (60, the figure this item proposed) days, and at most `MAX_WIDEN_REFS` (400) of them in one write across its rounds, the most recently asked first. Review #262 N3 sized the cap against the deadlines above: 400 refs take at least about 78 seconds of the bucket (an estimate: the widen fetches one ref at a time, so a slow round trip makes it longer; no widen was timed); `costmap.arch_prices`, the shortest at 5 minutes, fetches at most 40 refs of its own (about 6 seconds), and the other jobs have 15 or 30. The cap is per price group (service, Region) write, not per job (RN2). A job its deadline cuts off writes nothing for that group, so the old version stays current for every caller. At the pilot estimate above (about 300 listed refs in a busy group) a cap of 100 would leave about 200 refs reading "price not cached yet" after each EC2 switch; 400 covers that group with a third to spare. A ref beyond the cap is left out of the switch (`RefreshResult.deferred`, logged `costmap.prices.widen_deferred`) and does not hold it, as an unfetched one does not. A ref left out either way keeps its rows under the old version, reads as couldn't price ("price not cached yet") once the group has switched, and heals on its own caller's next ask (S5b's daily missing-refs run, the planner's next read, the moves' next run). Trade-off (worded by review #262 N1): a ref read every day from the cache but fetched by no caller for 60 days is not widened by the next switch, and reads as couldn't price until its caller's next ask, at most a day for a report (S5b's daily missing-refs run fetches it and queues the report again); that ask resets `asked_at`, so later switches widen it for another 60 days. So the gap comes once per 60-day lapse in asks, never at every switch; we take it rather than an unbounded widen.
- **A widened ref that could not be read is an attempt** (n3, 31 Dec 2026). Besides `RefreshResult.unfetched`, each one is written to `aws_price_attempt` with its error code (`PageCapError`, `KeyError`, `InvalidOperation`) and the run's time, in the switch's transaction, so the planner's one-hour cooldown and its "couldn't price" reasons see it. No web change.
- **The current version from an index** (n1, measured 31 Dec 2026). `CURRENT_SKUS` and `CURRENT_RATES` order each group's rows by publication date, version, then fetch time, and 0064's only index (region, service, fetched_at DESC) could not give that order, so both read every row of every version. On 410,400 rows (four Regions, 30 services, 12 versions each, 334 MB; `EXPLAIN (ANALYZE, BUFFERS)`, warm): `CURRENT_SKUS` 85 ms, `CURRENT_RATES` 4,179 ms for four Regions (149,000 buffers, a sort spilled to disk) and 1,468 ms for one. A plain index on (service, region, publication_date DESC, version DESC) took `CURRENT_SKUS` to 21 ms but left `CURRENT_RATES` at 4.9 s (`DISTINCT ON` still reads every row). Pruning every version but the current one and the one before (68,400 rows) gave 19 ms and 713 ms, and needs a DELETE grant the app role has never had (0064) and a job. Built: migration 0098 replaces 0064's index with `aws_price_rate_version_idx` (region, service, publication_date DESC, version DESC, fetched_at DESC), built `CONCURRENTLY` and safe to run again after a failed build (review #262 S1: the column is added `IF NOT EXISTS`, an INVALID index left behind is dropped and built again), and `CURRENT_RATES` walks each Region's services on it ("Using RECURSIVE, a WITH query can refer to its own output", PostgreSQL 16 §7.8.2), one index entry per group, then reads that group's rows: 19 ms and 283 ms for four Regions (8,844 buffers), 56 ms for one. Old versions stay. `tests/test_price_rate_version.py` checks the rows against the old query and the plan for the index.

### 3.3 v1 entries (assessed in S5b)

`role` says whether an entry can price the present (`P`), be a target (`T`), or both. Every entry carries the YAML fields of §3.1. Idle means the monthly cost at zero traffic.

| id | Status | Role | Drivers | Idle cost | Key vetoes | Key source |
|---|---|---|---|---|---|---|
| `ec2_on_demand` (+ `spot` purchase variant) | open | P, T | instance-hours by type and OS; Spot hours from our-account history; EBS; IPv4 | Floor × hours | V-SPOT, V-LOCAL-STATE (Spot) | "minimum of 60 seconds"; Spot two-minute notice |
| `ecs_ec2` | open | P, T | EC2 drivers | EC2 floor | as EC2 | "There is no additional charge for Amazon ECS orchestration." |
| `ecs_fargate` | open | P, T | vCPU-s, GB-s, ephemeral GB-s over 20 GB | Min tasks × size | V-GPU, V-FARGATE-SIZE, V-WINDOWS-ARM | Fargate pricing; task sizes to 32 vCPU / 244 GB |
| `ecs_express_mode` | open | T | Fargate drivers + ALB share | Fargate floor + ALB share | as Fargate, V-NON-HTTP | "There is no additional charge for using an Amazon ECS Express Mode service." |
| `ecs_managed_instances` | open | P, T | EC2 instance-hours + per-instance fee by type | Floor + fee | V-WINDOWS, V-MI-14D, V-CUSTOM-AMI | Fee "applies regardless of your EC2 purchase option"; 14-day drain |
| `eks_control_plane` (component) | open | P | cluster-hours at standard or extended rate | Cluster-hours | n/a | $0.10 / $0.60 per cluster-hour |
| `eks_ec2_nodes` | open | P | EC2 drivers | Node floor | n/a | Managed node groups "no additional costs" |
| `lambda_event` (+ provisioned concurrency, streaming variants) | open | P, T | requests; GB-s by architecture; provisioned GB-s | $0 without provisioned concurrency | V-LAMBDA-TIMEOUT, V-LAMBDA-CONCURRENCY, V-PAYLOAD, V-LONG-CONN, V-GPU, V-WINDOWS, V-LAMBDA-MEM, V-COLD-START, V-LOCAL-STATE | Quotas page; Lambda pricing |
| `lambda_managed_instances` | open | P, T | EC2 instance-hours + factor 0.15 (CPU) / 0.0975 (GPU G) × on-demand price + requests | ≥ 3 instances by default; scale-to-zero billing unknown (DC7) | V-LAMBDA-TIMEOUT-LMI, V-THREAD-SAFETY | "EC2 pricing discounts only apply to the underlying EC2 compute, not to the management fee." |
| `app_runner` | **closed_to_new_customers**; existing customers can keep running and create services; no new features | P (bill only) | unpriced | n/a | n/a | "we do not plan to introduce new features"; successor `ecs_express_mode` |
| `alb` | open | P, T | ALB-hours, LCU-hours, IPv4 per AZ | Hourly + IPv4 (never zero) | Lambda target: 1 MB, no WebSockets (row 31) | ELB pricing (row 30); LCU thresholds for a **new** ALB: DC17 |
| `nlb` | open | P | NLB-hours, NLCU-hours, IPv4 | Hourly + IPv4 | n/a | ELB pricing |
| `apigw_rest` | open | P | tiered requests, cache-hours | $0 (cache if on) | V-APIGW-TIMEOUT | REST quotas (row 33) |
| `apigw_http` | open | P, T | tiered requests (512 KB metering, DC18) | $0 | V-APIGW-TIMEOUT | HTTP API quotas (row 32) |
| `lambda_function_url` | open | P, T | none | $0 | V-PRIVATE | "There are no additional charges for the URL endpoint itself." (row 43) |
| `cloudfront_payg` | open | P, T | GB out, requests | $0 | n/a | Always free 1 TB / 10M requests (row 38) |
| `s3_cloudfront` | open | T | S3 GB-month and requests + CloudFront | Storage | n/a | Origin fetch from AWS origins free |
| `rds_instance` | open | P | instance-hours by class and deployment, storage, IOPS | 24×7 | n/a | Price List `deploymentOption` |
| `aurora_provisioned` (Standard, I/O-Optimized) | open | P, T (M23 only) | instance-hours, storage, I/Os | 24×7 | n/a | Aurora pricing (25% rule, DC30) |
| `aurora_serverless` | open | P, T (M23 only) | ACU-hours, storage, I/Os | min 0 paused: storage; min 0.5: 0.5 ACU × hours | V-AURORA-PAUSE (only if a min-0 change is ever proposed) | Auto-pause doc (row 34) |
| `rds_proxy` (component) | open | P | target vCPU or ACU-hours | per target | blocks auto-pause | RDS Proxy pricing |
| `dynamodb_on_demand` | open | P, T | read and write request units, storage | Storage | n/a | Row 39 |
| `dynamodb_provisioned` | open | P, T | RCU-hours, WCU-hours, storage | Provisioned floor | V-DDB-SWITCH | DynamoDB provisioned pricing |

**Components priced inside alternatives:** NAT (hourly + GB), interface and gateway endpoints, public IPv4 ($0.005 per hour, confirmed, still read from the Price List), and cross-AZ transfer (DC21).

*Cross-AZ transfer, settled 26 Dec 2026 (T17, DC21).* The bill records traffic between the zones of one Region as `<Region>-DataTransfer-Regional-Bytes` (us-east-1: no prefix), with one line for each side ("you'll see two `DataTransfer-Regional-Bytes` line items for each data transfer", CUR guide), and the EC2 On-Demand page charges it "at $0.01/GB in each direction" (the text is in the page's HTML; a fetch of the rendered page shows none, which is why DC21 had cited the RDS page). The AWSDataTransfer offer (version 20261216201215, read in eu-west-2, eu-west-1, us-east-1 and af-south-1) lists one charged product per Region for it: `transferType` "IntraRegion", 0.01 USD per GB, keyed by `fromRegionCode` (no `regionCode`). Beside it, `IntraRegion-xAZ-In` and `IntraRegion-xAZ-Out` are listed at 0.00; no guide says what the bill charges against them, so they are never the rate. Both drivers (`gb_out_of_az`, `gb_into_az`) now name that one product (`transferType: IntraRegion`, `usagetype__bare: DataTransfer-Regional-Bytes`, the ref the architecture move M7 already used): a GB that crosses is one GB out of its zone and one GB into the other, 0.02 USD in all. The old filters (`IntraRegion Outbound` / `Inbound`) matched no product, so the component could never be priced. The usage type is regional transfer, not cross-AZ only (review #239 N4, 31 Dec 2026): the Price List describes the product as "$0.010 per GB - regional data transfer - in/out/between EC2 AZs or using elastic IPs or ELB", and the same section of the EC2 page charges "public or Elastic IPv4 address" traffic and traffic to "an IPv6 address in a different VPC" at the same "$0.01/GB in each direction". A driver filled from `DataTransfer-Regional-Bytes` lines carries all of that. No code fills `gb_out_of_az` or `gb_into_az` yet; before one does, `test_t17_one_gb_from_the_bill_prices_at_two_cents_through_the_pricing_sum` pins the rule: the two 1 GB lines CUR shows for one GB moved price at 0.02 USD (one line per driver), never 0.04 or 0.01. The medium cap that waited for T17 is lifted; `options_version` moved from `oc9ddf9561df5` to the value in `tests/test_moves_catalogue.py`.

*One SKU per variant, settled 31 Dec 2026 (PRICES-2).* Every price ref of the catalogue (the S5b options and components, the architecture moves' refs, the region planner's) was counted against the public Price List bulk files of eu-west-2, eu-west-1, us-east-1 and af-south-1 (`apps/api/scripts/price_ref_inventory.py`; offers AmazonRDS 20261218175724, AmazonApiGateway 20261210175445, AmazonCloudFront 20261218175304 and the others named in the PR, fetched 31 Dec 2026). The refs below named zero or several SKUs; each now names one per variant in all four Regions, or says couldn't price with its reason. The rows are kept verbatim, decoys included (`tests/fixtures/pricing/price_list_rds_four_regions.json`, `price_list_apigw_four_regions.json`, `price_list_cloudfront_edge.json`; `tests/test_catalogue_price_refs.py`).

- **API Gateway REST cache** (8 SKUs before). The variant is the stage's cache size, the eight sizes `cacheClusterSize` takes ("Valid Values: 0.5 | 1.6 | 6.1 | 13.5 | 28.4 | 58.2 | 118 | 237", CreateStage, read 31 Dec 2026); each pins `cacheMemorySizeGb` of the "Amazon API Gateway Cache" product. Nothing fills the size yet (the present door prices requests only), so a cache with no size is couldn't price.
- **Aurora provisioned and Serverless v2** (0 SKUs before: `storage: $variant` matched no row, and the I/O ref matched 2 or 3). The variants are engine × storage configuration (`mysql_standard`, `mysql_io_optimized`, `postgresql_standard`, `postgresql_io_optimized`): each engine has its own instance and ACU product, and the usage type names the configuration (`InstanceUsage:` / `InstanceUsageIOOptimized:`, `Aurora:ServerlessV2Usage` / `Aurora:ServerlessV2IOOptimizedUsage`). Storage and I/O are priced from the `Any` engine row: AWS lists no Aurora MySQL Standard storage or I/O row at all, and every engine row it lists costs what `Any` costs (checked in all four Regions); the `Any` row also keeps out the Limitless preview I/O row listed at 0.00 (an Aurora PostgreSQL row), and `usagetype__bare` would keep it out were AWS to list it under `Any`. M23 takes the engine from the cluster's `Engine` as read (`node.db_engine`: `aurora-mysql`, `aurora-postgresql`; anything else is couldn't check, "refresh the map"). The bill tells the configuration only from lines some variants name and others do not: a Standard cluster's I/O line, priced alike under every variant, used to make `bill.aurora_io_optimized` unknown for every Standard cluster, so M23 could not fire for one; it now reads false.
- **RDS DB instance** (27, 62 and 180 SKUs before). The engine comes from the customer's resource as read (DescribeDBInstances `Engine` to the Price List `databaseEngine`: `mysql` MySQL, `postgres` PostgreSQL, `mariadb` MariaDB; `$db_engine`, `rates.rds_engine`; an Aurora engine is not an RDS engine, review #262 S2), because only the account says which engine runs. The licence model is fixed in the ref, "No license required": the open-source engines' only licence ("RDS for MySQL - general-public-license", "RDS for PostgreSQL - postgresql-license", CreateDBInstance `LicenseModel`, read 31 Dec 2026); Oracle, SQL Server and Db2 (licence model and edition) and RDS Custom map to no engine, so they are couldn't price with their own reason (`licensed_engine`), never another engine. The deployment option is the variant (`single_az`, `multi_az`): the bill's usage type names it (`InstanceUsage:` / `Multi-AZUsage:`, `RDS:GP3-Storage` / `RDS:Multi-AZ-GP3-Storage`), and `deploymentOption` keeps out Multi-AZ DB clusters ("Multi-AZ (readable standbys)"), mirrors and Outposts. Storage and IOPS pin GP3 and the engine. The report job fills `$db_engine` from `node.db_engine`; without it a bill line matches three engines and is not counted (fail closed).
- **RDS Proxy** (0 SKUs before: the family is `RDSProxy`, and no `ProxyServerlessUsage` row exists). `RDS:ProxyUsage` per vCPU-hour ("RDS Proxy is priced per vCPU per hour", RDS Proxy pricing, read 31 Dec 2026) and `RDS:Proxy-ASv2-Usage` per ACU-hour, both pinned to the target's engine; the ACU charge is listed for the Aurora engines only, so any other engine names no SKU for it.
- **CloudFront** (0 SKUs before: edge rows carry no Region). AWS charges by edge location: "You will only be charged fees specific to the edge locations from which the content was actually delivered" (CloudFront pay-as-you-go pricing, read 31 Dec 2026), and viewers "connect to one of CloudFront's hundreds of edge locations nearest to them". The customer's Region says nothing of where its viewers are: a UK-hosted app serving Lagos pays the "South Africa, Kenya, Nigeria, Egypt, and Middle East" rate (0.110 USD per GB for the first 10 TB) rather than Europe's (0.085), and the bulk file keeps South Africa (`ZA-`) and Middle East (`ME-`) apart with no rule for Nigeria. So there is no honest mapping: the refs need `$edge_location`, which nothing fills, and say couldn't price with the reason `edge_location` ("CloudFront charges by where your viewers are, and we can't tell that from your account yet, so we don't guess a price."). Filling it later needs the viewers' edge areas from the bill (CloudFront usage types are prefixed by area), a fetch without `regionCode`, and requests split HTTP (`Requests-Tier1`) from HTTPS (`Requests-Tier2-HTTPS`).

*Review #262 (31 Dec 2026).*

- **M23 prices one instance class.** An Aurora cluster can mix instance classes, and Serverless v2 capacity with provisioned instances ("a mixed-configuration cluster", How Aurora Serverless v2 works, read 31 Dec 2026), and AWS bills Serverless v2 per ACU-hour at a higher rate under I/O-Optimized (Aurora pricing, read 31 Dec 2026). M23 prices the switch on one class's instance hours, so it prices only a cluster whose bill shows one class and no ACU capacity: `bill.aurora_mixed` (`deploy/joined.py`) is true when the bill holds a second class's hours or Serverless or Limitless ACU lines, and M23 then says couldn't check ("aurora_mixed"), never one class's price for every hour (before, a writer db.r6g.large and a reader db.r6g.4xlarge showed 551.52 USD a month where the cluster's own figure is about 85). The ACU lines count in the cluster's I/O share, as every line the switch reprices does; the share still leaves out the Aurora lines the switch does not reprice (backup, backtrack, replicated write I/O, extended support), which AWS's 25% guideline counts as spend: a known gap, queued (review #262 RN4). For an Aurora cluster `node.db_class` is the one class all its instances share, unknown when they differ or one is `db.serverless`. M23 gives those reasons before it reads the bill's quantities, so a Serverless-only cluster says why, and an I/O-Optimized cluster, whose bill has no I/O line because AWS charges none, says so for good (`aurora_io_not_billed`), never "fills in at the next daily cost update" (RN1). Pricing each class (and the ACU line under both configurations) is left for later: the refs M23 fetches name one class.
- **RDS engines only on the RDS DB instance path.** `rates.RDS_ENGINES` holds MySQL, PostgreSQL and MariaDB. An Aurora engine on an `rds` workload (an Aurora instance read when its cluster was not) is not counted under `rds_instance`, and an option whose refs need the engine is never counted without one (`deploy_jobs._bill`). Oracle, SQL Server, Db2 and RDS Custom say couldn't price with their own reason, `licensed_engine` ("priced by their licence and edition, which we don't price yet"); RDS Proxy in front of RDS for SQL Server (which RDS Proxy supports, RDS Proxy pricing, read 31 Dec 2026) is not priced for the same reason.
- **Fetched and checked.** The weekly catalogue check fetches and checks each `$db_engine` ref once per engine it is listed for (`PriceRef.engines`: the RDS storage and IOPS refs for MySQL, PostgreSQL and MariaDB; RDS Proxy per vCPU-hour for those and the two Aurora engines; per ACU-hour for the two Aurora engines): 6 + 6 + 5 + 2 refs a Region a week. A report records M23's refs for each one-class Aurora cluster with the presents' missing refs (`deploy_jobs.aurora_refs`): the class under both storage configurations and the storage and I/O rows, so the daily missing-refs run fetches them and records them as asked.

Expected and left as they are: the region planner's own refs by usage type (e.g. `BoxUsage:t3.medium`, `InstanceUsage:db.m5.large`) name several products by design; it picks one by the bill line's own rate (ADR-035). `options_version` moved from `o85a3bd551aef` to the value in `tests/test_moves_catalogue.py`; moves unchanged. The version is part of each change's decision key (`deploy/plan.py`), so on staging every approved re-platform review shows as changed and pending again, and every open build request is marked changed once; no customer has approvals yet, and both features are off by default.

**Operational burden** (`ops_burden.level`) is our own assessment, not an AWS rating:

- Low: Fargate, Express Mode, Lambda.
- Medium: ECS Managed Instances, Lambda Managed Instances, EC2 in an ASG.
- High: ECS on self-managed EC2, EKS nodes.

It is **display only**. It does not enter ranking, which uses money, effort and confidence (§4.9), so it cannot tilt a recommendation without evidence.

### 3.4 Known, not assessed in S5b

These exist and are open (unless stated), but S5b can never recommend them: their price is unconfirmed, a blocking fact can't be read, or no move needs them. They are listed so the report can answer "what about X?", and they carry **no** freshness CI or quarterly check. Moving one into §3.3 needs a catalogue PR with full fields.

| Option | Status | One source | Why not assessed in S5b |
|---|---|---|---|
| Lambda Web Functions | open | whats-new/2026/10/aws-lambda-web-functions/ | Node.js only and runtime couldn't be checked; idle billing unknown (DC6) |
| Lambda MicroVMs | open | whats-new/2026/06/aws-lambda-microvms/ | Built for isolated sandboxes, not ordinary workloads |
| CloudFront flat-rate plans | open | AmazonCloudFront/…/flat-rate-pricing-plan.html | Pro and Business prices unconfirmed (row 37, DC3); unsupported features couldn't be checked (config not read) |
| Fargate Spot | open | AmazonECS/…/AWS_Fargate.html | No confirmed price source (DC15) |
| EC2 burstable T family | open | AWSEC2/…/burstable-performance-instances.html | No move targets it; credit rate unconfirmed (DC16) |
| EKS on Fargate | open | eks/latest/userguide/fargate.html | Needs pod facts (DaemonSets) we can't read |
| EKS Auto Mode | open | eks/latest/userguide/automode.html | Needs in-cluster facts; beyond basic EKS visibility |
| Aurora DSQL | open | aurora-dsql/…/billing-metering.html | Prices and idle cost unconfirmed (row 41, DC4) |
| Aurora provisioned → serverless (move M33) | n/a | AuroraUserGuide/aurora-serverless-v2-auto-pause.html | Sizing ACUs from an instance needs DC8 |
| Aurora serverless → provisioned (move M34) | n/a | rds/aurora/pricing | Sizing an instance from ACUs needs DC8 |
| ElastiCache serverless and nodes; MemoryDB | open | elasticache/pricing; memorydb/pricing | No metric source for serverless ECPU demand (DC20) |
| API Gateway WebSocket | open | api-gateway/pricing | Idle and maximum duration unconfirmed (DC11) |
| Amplify Hosting | open | amplify/pricing | Two AWS pricing pages disagree (judge contradiction 8); present cost comes from the bill for M32 |
| Lightsail instances, containers, object storage and CDN | open | lightsail/pricing | Bundles; no move; Price List presence unconfirmed |
| AWS Batch, Elastic Beanstalk | open | batch/pricing; elasticbeanstalk/pricing | No charge of their own; priced as the compute underneath |
| AWS Step Functions | open | step-functions/pricing | Orchestration, not a host |
| SQS, SNS, EventBridge | open | sqs/pricing | Used as demand signals, not as targets |

### 3.5 Migration effort (our estimates)

AWS publishes no effort figures. Ranges are **our estimates** in engineer-days (min, mode, max), used as a triangular distribution, shown as "our estimate", and recalibrated quarterly from design-partner reports (**C1**). `dual_run_days` is the overlap during which both deployments run. App Runner uses AWS's guide ("24-48 h for rollback").

| From → to | Effort | Dual run (days) |
|---|---|---|
| Scaling-setting moves (M13–M18, M20, M21) | 0.25, 0.5, 2 | 0 |
| Graviton (M19) | 1, 3, 10 | 1, 3 |
| EKS standard-support upgrade (M22) | 1, 3, 10 | 0 |
| Aurora Standard ↔ I/O-Optimized (M23) | 0.25, 0.5, 1 | 0 |
| ASG or EC2 → ECS Fargate / Express Mode (M24) | 5, 10, 20 | 2, 7 |
| ASG, EC2 or ECS → Lambda (M25) | 10, 15, 30 | 3, 14 |
| Lambda → ECS Fargate / Express Mode (M26) | 3, 5, 10 | 2, 7 |
| Lambda → Lambda Managed Instances (M27) | 1, 2, 4 | 1, 3 |
| ECS Fargate → ECS Managed Instances (M28) | 1, 2, 3 | 1, 2 |
| ECS on EC2 or MI → Fargate (M29) | 1, 2, 5 | 1, 3 |
| App Runner → Express Mode (M31) | 2, 3, 5 | 1, 2 |
| Static → S3 + CloudFront (M32) | 0.5, 1, 3 | 1, 3 |
| DynamoDB capacity mode (M35, M36) | 0.25, 0.5, 1 | 0 |

### 3.6 Freshness

These checks apply to the §3.3 entries only.

- **CI** (`tests/test_options_catalogue.py`, every PR, plus a daily scheduled run `catalogue.freshness`): every entry has sources and `verified_at ≥ today − 120 days`. A stale entry fails with its id.
- **Weekly** (`catalogue.verify_prices`, our account): every `price_ref` is resolved for us-east-1 and the Regions in use. A failure opens an issue labelled `catalogue` and marks the option couldn't price until fixed.
- **Quarterly** (first week of January, April, July and October; release-checklist task): re-read sources, statuses, hard limits, Region lists and open DCs; bump `verified_at` and `options_version`. Limit changes update `vetoes.yaml` in the same PR. The §3.4 table is skimmed for options that could move in.

---

## 4. Cost models and the decision method

### 4.1 Pipeline

```
profile + snapshot + bill + answers
   → capacity simulator, per option (one simulator for present and alternatives)   § 4.2
   → Price List prices                                                            § 3.2
   → list cost; gate on the present against the bill                              § 4.3
   → held commitments with utilisation check (effective cost)                     § 4.6
   → Monte Carlo with common random numbers (P10/P50/P90)                         § 4.7
   → break-even, payback, vetoes at every k, ranking                              § 4.5, 4.8, 6.3, 4.9
```

All of this is pure Python with no I/O (`costmap/deploy/`), called from the ADR-023 planner. Same inputs give the same plan bytes. `facts_hash` covers the profile, the options and vetoes versions, the Price List versions and the answers.

### 4.2 The capacity simulator

One function, `simulate(option_config, demand_series, calibration, sample) -> driver quantities`, prices **every** configuration: the present, the tuned present and every alternative. An option config holds the unit size, floor, ceiling, scaling rule, schedules and option minimums.

- **The present** is simulated from its **configured** settings (from §1.2 and the snapshot), not from observed capacity.
  - A target-tracking policy uses its target value.
  - Step and simple policies, and groups with no policy, are emulated: fixed desired capacity as fixed; step policies as target tracking at the time-weighted mean CPU observed while capacity was changing (design choice). The gate (§4.3) measures how good that emulation is.
- **Instance- and task-based options** (EC2, ECS on EC2, ECS Managed Instances, Fargate, Express Mode, Lambda Managed Instances, EKS nodes), hourly:

  ```
  need_vcpu_h = a + b × r_h                                                (§2.5)
  units_h     = clamp(floor_h, ceiling, ceil(need_vcpu_h / (vcpu_per_unit × target_util × 3600)))
  floor_h     = max(configured or option minimum for hour h (schedules applied),
                    2 if live and downtime ∈ {minutes, hours} else 1)
  ```

  - **Two-AZ floor.** The two-unit floor for live, low-tolerance applications follows REL10-BP01 ("Deploy and operate all production workloads in at least two Availability Zones").
  - **Target utilisation.** `target_util` is the configured target, else 0.5 (design parameter) for alternatives.
  - **Unit size.** The present uses its own unit size. Alternatives take the smallest size with `memory_gib ≥` present memory per unit × `mem_used_p95` (present memory if couldn't check).
  - **Option minimums.** Lambda Managed Instances' floor is 3 (AWS default). Fargate bills a 1-minute minimum per task start.
  - **Packing.** MI and ECS on EC2 pack tasks first-fit-decreasing.
- **Lambda (Event Functions), present:** requests from `Invocations`, GB-s from `Duration` Sum × derived memory.
  - This is circular by construction: memory is derived from the billed GB-s. So the gate checks only requests, provisioned concurrency and front door for Lambda present models. The memory derivation is validated by T14 instead.
- **Lambda as a target**, per hour:
  - `requests_h = r_h`;
  - `gb_seconds_h = r_h × max(b × 1769/1024, latency_avg_s × mem_gb)`.

  `1769/1024` (about 1.7275) GB-s per vCPU-s restates "At 1,769 MB, a function has the equivalent of one vCPU (one vCPU-second of credits per second)" (Lambda developer guide, configuring memory, and the Lambda quotas page; DC32, confirmed) in the gigabytes Lambda bills, which are 1,024 MB: the Lambda pricing page's examples divide by 1,024 ("360,000 * 1536MB/1024 MB = 540,000 GB-s"; all three read 31 Dec 2026). The code has `GB_S_PER_VCPU_S = 1769 / 1024` (`costmap/deploy/simulate.py:150`, pinned by `test_deploy_simulate.py::test_one_vcpu_is_1769_mb_in_lambda_gb`). *Corrected 31 Dec 2026:* this section and §8 said `1.769`, the MB figure read as GB (#172 review I6, 22 Dec 2026, fixed the code then), which is about 2.4% too high. The translation is **our model**, validated by the round trip (a2) in §8. `mem_gb` is sampled from {0.5, 1, 2} (design parameter). Provisioned concurrency is added when Q-A6 is "no" or unanswered for a live application.
- **Front doors:**
  - present ALB from `ConsumedLCUs`; a new ALB from the four LCU dimensions (DC17);
  - API Gateway: tiered requests;
  - function URL: $0;
  - CloudFront: above the always-free allowance at account level.
- **DynamoDB:**
  - **on-demand:** consumed units × request-unit price (1:1 is DC9; confidence capped at medium until then);
  - **provisioned:** the hourly level is `ceil(max per-second consumed in the hour ÷ 0.7)`, from tier F, else the hourly Maximum (DC9). 0.7 is AWS's default autoscaling target per the research digest (DC19).
  - *DC9 and DC19, read 22 Dec 2026 (plan Task 23).* Read and write request units have the same sizes as capacity units (on-demand-capacity-mode.html), so on-demand is consumed units × request-unit price. The `Consumed*CapacityUnits` Maximum is the largest single request, not a rate (metrics-dimensions.html); the per-second rate is the 1-minute Sum ÷ 60, so the "hourly Maximum" fallback above is not usable and DC9 stays **unconfirmed**: M35 and M36 stay capped at medium. Switching to on-demand is allowed "up to four times in a 24-hour rolling window" (on-demand-capacity-mode.html); the console's auto scaling default is "Target utilization: 70%" (bp-switching-capacity-modes.html), confirming 0.7 (DC19).
- **Static:** S3 data-transfer-out and requests from the bill become CloudFront GB and requests. The cache-hit share is sampled in [0.5, 0.95] (design parameter).

### 4.3 Price the present (the gate)

1. **Price check** (tests the Price List mapping): Σ bill `usage_quantity` × Price List rate against the bill's list cost for the same lines, within 1%. This needs `list_cost_usd` (Amendments A1). A failure is a mapping bug and stops the workload.
2. **Simulator check** (judge (a)): the simulator's present list cost over the last 30 days against billed `list_cost_usd` for the same nodes. **ε** = (simulated − billed) ÷ billed per application. The gate is |ε| ≤ 5%. Because the present is simulated from its settings rather than its observed capacity, ε measures the simulator's error on a known answer: the error that then applies to every alternative it prices.

**Coverage.** An application is judged if modeled workloads cover ≥ 80% of its billed cost (design parameter); otherwise it is "not judged".

**Gate outcomes.**

- **Fail:** re-platform moves are suppressed for that application, with the message "Our model of how this app runs today is X% off its bill, so we don't compare other ways to run it yet." Bill-based tune moves (M19, M21, M22, M23) still show.
- **Pass:** ε enters the Monte Carlo as U[−|ε|, +|ε|] on every simulated cost.

### 4.4 Price alternatives

- **Tuned present.** Kept tune moves are applied to the present config and re-simulated, giving the **tuned present** (T-present). Re-platform savings are measured against it, so a saving is never counted twice.
- **Amended (S5b PR 11 fix round 1, X16 DECISION 2).** The daily drift check measures against the same basis: the T-present with every tune move the planner keeps today, whether or not the customer marked it done (§7). There is no second "present as it runs" basis.
- **Alternatives.** Each surfaced alternative is simulated over the same 30-day demand in the same Region.
- **Couldn't price.** A couldn't-price alternative is shown without a number.

### 4.5 Break-even

**Curves.**

- `C_P(k)` is the simulator's cost of the T-present config with demand scaled by a traffic multiplier k. Every `r_h` and demand-driven driver is multiplied by k; floors and fees are not. The cost is on the effective basis (§4.6), with the ε noise term.
- `C_A(k)` is the same for alternative A.
- Commitment effects are held at their k = 1 value (an approximation): the present's discount and the alternative's commitment change move each curve by a constant a month at every k, so at small k break-even overstates the alternative's benefit.
- Both are evaluated at 41 log-spaced points from 0.05 to 20 (design parameter), using **common random numbers**: the same Monte Carlo draws (traffic months, parameters, ε) at every k and for every option. The curves are smooth in k, and their difference is not noise.

**Finding break-even.**

- Scan the grid for every sign change of `C_P − C_A` on the P50 curves.
- Bisect each bracketing interval to 0.1% (zero, one or more crossings; all are reported).
- No sign change gives "A is cheaper at every traffic level from 5% to 20× today's" (or the reverse).

**Vetoes along the curve.** Vetoes are re-evaluated at every k, because concurrency and request rate scale with k. A vetoed stretch of a curve is drawn hatched, labelled "not possible at this traffic" and with the veto named. A crossing inside a vetoed stretch is not reported as break-even.

**What the chart shows.**

- the P10–P90 band;
- k = 1 marked as "your traffic today";
- the 12-week traffic range;
- the trend extended six months.

`k*` and the margin at k = 1 are stored as `F-breakeven-…`.

#### 4.5.1 The 12-week traffic range (PRD 3d-4; 31 Dec 2026; PR #261 review rounds 1 and 2)

The chart's "your traffic over the last {n} weeks" band, written under it as "Over the last {n} weeks your traffic ran from {lo} to {hi}." It is the quietest and the busiest **week** of the last 84 days, or of the days read when the application or its front door is younger than that, each as a multiple of today's traffic, on the same k axis as the curves. {n} is the whole weeks from the first whole day read to the window's last day, 4 to 12 (review round 2, S4): a range over 5 weeks of readings never says 12.

**Why weeks, not days.** k on the curves is a sustained level: every hour of today's traffic month times k (§4.5, §4.7), and that month already holds the day-to-day spread of its 56 source days. A single busy day in an ordinary month is a month at about 1.07 times, not 3 times. So the range is of weekly levels, the trend-cycle at the week's scale (FPP3 §3.2: to look at turning points, use the trend-cycle rather than the seasonally adjusted data, which keeps the remainder; §3.3: "a 7-MA can be used to estimate the trend-cycle of daily data with a weekly seasonality"). One holiday, outage or load test then moves its week by its share of the week's traffic, a seventh when every day is alike (about a fifth for a business application's weekday, a fiftieth for its Sunday), and day-to-day noise mostly cancels. In the review's cases, single days read 0.107 to 1.072 for a business application over Thanksgiving, Christmas and New Year, 0.51 to 1.78 for a steady level with day-to-day noise (lognormal, sd 0.25), and 0.35 to 1.54 for a Friday–Saturday weekend; weeks read 0.70 to 1.07, 0.82 to 1.23 and 1.00 to 1.00.

**Where it comes from.** The hourly demand series the profile job already stores (`map_metric_series`, hourly points, kept 400 days and read up to 365 days back on the first build: §2.3), read by the report job the same way the curves read it (`features.demand`). So the range and k are in the same units, and nothing new is called in AWS or kept longer. CloudWatch keeps hourly points for 455 days, so the stored series can always cover 12 weeks once it has existed that long. Three other sources were looked at and not used: the bill's daily usage (billing units such as LCU-hours, not k, and its newest day is still filling), the drift table (`map_drift_state`, which holds the last 28 cost margins, not traffic), and the profile's features (summaries, not days).

**The demand series starts where its door is known to exist.** No collector stores when a load balancer or target group was created, so a new demand series is read 365 days back. A front door newer than the compute (added, or replaced with a new ARN by infrastructure as code) has no point before it existed. `features.demand` starts the series where the demand's resource is known to exist (§2.4: its first point, or an earlier point of the same load balancer's, target group's or queue's other series), not at the workload's first point (its CPU may go back a year), so the hours before are unknown, not zero traffic: the range leaves their days out, today's traffic month is built from the days since (`history_of` starts at the series), and judge (a) says there isn't enough history while the door is younger than the bill period. Inside the series a count metric's quiet hour is a true zero, because the load balancer reports no point when no request flows (§2.2). A door with no point at all in the whole read, and nothing else of it stored, keeps the workload's first point, as before. A door that sat idle before launch (deployed, but no request yet) reads its idle weeks as zero traffic where its load balancer's LCUs or its target group's healthy hosts were read through them (YEAR-DEMAND review round 1 S2: they are readings, the door was there and no request came); where it has no such series (API Gateway, CloudFront, a target group newer than its load balancer) those weeks are unknown, so its options say "couldn't check: history" until its first request is 30 days old (the bill period). When several demand series are read (an older and a newer target group), the series starts at the oldest one's. Only the report job calls `features.demand`; the profile's own features, the calibration, judge (c)'s window and the back-test's year read the same start through `features.hourly` and `features.first_hour` (§2.4, YEAR-DEMAND, 1 Jan 2027).

**How it is worked out** (`deploy/traffic.py`, at report time, from the same series as the traffic month):

- **The window.** The 84 local days (the application's time zone) ending with the newest whole local day before the end of the newest complete bill day, which is where today's traffic month (§4.7) ends. The bill's newest day, still being filled, and anything after it are never in the window.
- **A day counts only when all 24 of its local hours were read.** A day with a missing hour, or with no reading at all, is left out, never read as zero. A clock-change day (23 or 25 hours) is not a whole day and is left out, as the traffic month's draws leave it out.
- **Weeks.** Every run of 7 consecutive days in the window counts when all 7 days count (a 7-day moving average, so no choice of which day a week starts on). A week's level is its demand divided by today's demand for the same 7 days, each day's today being today's mean day of its kind (weekday or weekend), the mean of the traffic month's source days (the last 56 complete local days, §4.7, drawn weekday from weekday and weekend from weekend; FPP3 §3.2 y_t/S_t, §3.4). Every week holds each day of the week once, so a weekend on other days than the draws' Saturday and Sunday doesn't widen it, and a kind of day with no traffic today (an internal tool idle at weekends) divides nothing by zero.
- **A week holding a left-out day is left out.** In most zones at most one clock change falls in 84 days, so it costs at most 7 of the 78 weeks; a gap in the readings costs the weeks that hold it.
- **The range is the lowest and the highest weekly level**, not a P10–P90 band. The page says "ran from … to …"; it is what happened, not a forecast.
- **Too little history.** With fewer than 22 weeks of 7 (28 consecutive whole days, the same 28-day floor as "How it runs"), the range is null with the reason `history`, and the page says "we need 4 weeks of readings in a row" (a clock change or a gap costs the 7 weeks holding it, so 29 or more days can still be too few). When the readings stop before the end of the newest complete bill day (the profile job is behind), today's traffic month can't be built: `readings_behind`. When today's traffic month has no traffic at all: `no_traffic_today`.
- **Stored and served.** Each workload's plan stores `traffic_range` (`lo`, `hi`, `days`, `blocks`, `first_day`, `last_day`, `reason`, and `from_day`, the first whole day read), and the facts hash includes it. The break-even route sends that workload's `lo` and `hi` to three significant figures as `range12w` (a tiny level stays non-zero; the page shows one below 0.005 as "under 0.01 times today's traffic"), with the whole weeks from `from_day` to `last_day` (at most 12) as `range12wWeeks`, or null with why in words as `range12wWhy`, which the page shows under the chart. The page shows the why only when the option's curves exist, that is when the demand covers the 30-day bill period: with fewer days the option itself is "couldn't check: history", and that reason says why. `readings_behind` never reaches the page for the same reason (with the readings short of the bill's end there are no curves); it is stored for support.

Sources (accessed 31 Dec 2026; re-read 1 Jan 2027 for YEAR-DEMAND and its review round 1, with the four added below):

- Application Load Balancer CloudWatch metrics ("If there are no requests flowing through the load balancer or no data for a metric, the metric is not reported"; `ConsumedLCUs` "Reporting criteria: Always reported"; `HealthyHostCount` "Reported if there are registered targets"; re-read 1 Jan 2027): https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html
- CloudWatch GetMetricData ("Data points with a period of 3600 seconds (1 hour) are available for 455 days (15 months)"): https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html
- R. J. Hyndman and G. Athanasopoulos, *Forecasting: Principles and Practice*, 3rd ed., OTexts: §3.2 Time series components ("for multiplicative data, the seasonally adjusted values are obtained using y_t/S_t"; seasonally adjusted series "contain the remainder component as well as the trend-cycle … If the purpose is to look for turning points in a series, and interpret any changes in direction, then it is better to use the trend-cycle component rather than the seasonally adjusted data"), https://otexts.com/fpp3/components.html ; §3.3 Moving averages ("a 7-MA can be used to estimate the trend-cycle of daily data with a weekly seasonality"), https://otexts.com/fpp3/moving-averages.html ; §3.4 Classical decomposition, https://otexts.com/fpp3/classical-decomposition.html
- Amazon SQS, Available CloudWatch metrics ("All metrics emit non-negative values only when the queue is active"; `ApproximateNumberOfMessagesVisible` "Reported if the queue is active"), read 1 Jan 2027: https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-available-cloudwatch-metrics.html
- FPP3 §13.9 Dealing with outliers and missing values ("it is worth considering whether the missingness will induce bias in the forecasting model"; "we could just take the section of data after the last missing value"), read 1 Jan 2027: https://otexts.com/fpp3/missing-outliers.html . Chapter 3 has no passage on missing values.
- Amazon SQS, Monitoring queues using CloudWatch ("CloudWatch considers a queue to be active for up to six hours if it contains any messages, or if any action accesses it"), read 1 Jan 2027: https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/monitoring-using-cloudwatch.html
- AWS Lambda, Types of metrics for Lambda functions (invocation metrics are "binary indicators of the outcome of" an invocation; `ConcurrentExecutions` "The number of ... instances that are processing events"; no function metric our plan reads is reported without an invocation), read 1 Jan 2027: https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-types.html

### 4.6 Held commitments: utilisation check, never blind discounts

Inputs: the `commitment` table (Savings Plans, EC2 and RDS RIs with `ends_at` and utilisation) and the bill.

1. **List basis first.** `present_list` and `alt_list` are always both shown.
2. **Portability.** Each commitment either carries over to the target or does not:

   | Held | Carries over to |
   |---|---|
   | Compute Savings Plan | EC2, Fargate, Lambda; the EC2 part of ECS MI and LMI (not their fees) |
   | EC2 Instance Savings Plan | EC2, same family and Region |
   | EC2 RI | EC2 matching the reservation (size flexibility DC22) |
   | RDS RI | RDS of the reserved class (Aurora serverless not covered, DC22) |

3. **Utilisation check.** A Savings Plan is a fixed $/hour. Moving to a cheaper option can leave part of it unused. Day by day (daily because `cost_resource_daily` is daily; hourly needs the hourly CUR, a later refinement), using the bill's Savings Plan effective cost on each line:

   ```
   freed_d      = commitment spend applied today to the usage being moved
   absorb_d     = alt eligible usage at the plan's rate for that service
                  (rate per service: DC24; until then the moved usage's observed
                   discount is used and confidence is capped at medium)
   elsewhere_d  = on-demand eligible usage elsewhere in the account that the freed
                  commitment would float to (from the bill)
   lost_d       = max(0, freed_d − absorb_d − elsewhere_d)
   ```

   - The alternative's effective cost = its eligible usage covered up to `freed_d` at the plan's rate, plus the rest at list, plus `lost_d`.
   - `lost_d` is counted each day until `ends_at`, monthly in the comparison and in total as **stranded commitment** in the one-off cost.
   - The discount is **never** applied to all alternative usage.
4. **Commitments that do not carry over** count their whole remaining cost on the moved usage as stranded (worst case: no other usage absorbs it; the report says so).
5. **Fees are never discounted:** the ECS MI, EKS Auto Mode and LMI fees.
6. **No "up to" figures anywhere.** Future commitments get one line pointing to the commitments advisor (R8) and no number.

### 4.7 Monte Carlo

**Draws.** N = 2,000 per (workload, option) (design parameter), in reports **and** drift. The same draws (common random numbers) are used across all k and all options of a workload. Each draw samples:

| Input | Distribution |
|---|---|
| Traffic month | Block bootstrap of 30 days from the last 56 days of tier H, weekdays from weekdays and weekend days from weekend days |
| `b` | Normal(b̂, se), truncated at 0 |
| Sizing unknowns | Lambda `mem_gb` ∈ {0.5, 1, 2}; cache-hit share U[0.5, 0.95]; LMI concurrency per instance U[1, 4] × vCPU (design parameters) |
| ε | U[−\|ε\|, +\|ε\|] |
| Effort, dual run | Triangular from the catalogue |

**Seed.** `SeedSequence(entropy=stable_u128(workload_id), spawn_key=(stable_u32(option_id),))`, where `stable_*` is SHA-256 of the id. The seed **does not** depend on the day's data, so drift changes only when data changes. The plan is reproducible (same facts, same plan).

**Pinning.** The numpy version is pinned and recorded in `map_report.plan.method`. A golden test pins P10/P50/P90 of a fixture to the cent.

### 4.8 Payback

```
one_off = effort_days × engineer_day_cost
        + dual_run_days × alt_daily          (the present is paid anyway; only the alternative is extra)
        + stranded_commitment
payback = one_off / monthly_saving   if monthly_saving > 0, else "never" (+∞)
```

- **Percentiles.** Computed per draw. "Never" sorts above every finite value. P50 is "never" if at least half the draws save nothing; P90 is "never" if at least 10% do.
- **Day rate.** `engineer_day_cost` is a workspace setting with no default (Q11). Unset, the report shows effort in days and the cash part of the one-off cost.

### 4.9 Ranking and gates

1. **ADR-023 resilience moves first** (M11, M12).
2. **Stay-and-tune moves (§5)**, ordered by P50 saving per engineer-day.
3. **Re-platform moves (§6)** are **recommendations** only if all of these hold:
   - the application passed the gate (§4.3);
   - no veto is true and no `block` veto is unknown;
   - P10 monthly saving against the T-present > 0;
   - P50 payback ≤ 12 months (design parameter), when a day rate is set;
   - confidence ≥ medium.

   **Exception: M31** (App Runner → Express Mode) is status-driven. It is exempt from the P10 and payback conditions and is shown even if it costs more, with the difference stated. The gate, veto and confidence conditions still apply.
4. **Everything else** goes into "Other ways to run it" with a plain reason ("costs more", "couldn't price", "blocked: …", "couldn't check: …", "not enough history").
5. **At most one re-platform recommendation per workload.**

Detect thresholds in §5 and §6 are **screening only**. They choose what to evaluate; only the cost model and these gates create a recommendation.

---

## 5. Stay and tune (M13–M23)

**Common fields.**

- Pillars are in ADR-023 order: Operational excellence, Security, Reliability, Performance efficiency, Cost optimisation, Sustainability.
- Well-Architected ids are the consolidated ids since 16 Nov 2026. COST05, COST04 and REL07 are cited at question level until DC13.
- Savings come from §4 (effective basis, P10/P50/P90); the formula given is the P50 core.
- IaC snippets are rendered from facts. Nothing is applied (AC8).

### M13 Scale on target tracking, with warmup
- **Detect.** ASG or ECS service with only step or simple policies, or none, and `peak_to_mean_h ≥ 1.5`. Or target tracking without default instance warmup.
- **Requires.** 2.2.0 scaling settings.
- **Saving.** Simulated present − simulated with target tracking (same simulator), × unit price.
- **Pillars.** +1, 0, +1, +1, +1, +1.
- **WA ids.** COST06-BP03, PERF02-BP04, REL07.
- **Sources.** "We strongly recommend that you use target tracking scaling policies …"; "we strongly recommend that you enable and configure the default instance warmup. It is not enabled or configured by default."; ECS: "Target tracking is the easiest mode to use."
- **Confidence.** High if R² ≥ 0.7 and ≥ 28 days of history; else medium.
- **Steps and IaC.** `TargetTrackingConfiguration`; `DefaultInstanceWarmup`; ECS `ECSServiceAverageCPUUtilization`.
- **Rollback.** Restore the quoted previous policies.
- **safe_without_answers.** Yes.

### M14 Scheduled scaling for the daily and weekly shape
- **Detect.** `diurnal_amplitude ≥ 1.0` or `weekend_ratio ≤ 0.5`, with a stable shape (each of the last 4 weeks' `weekly[168]` correlates ≥ 0.8 with their mean).
- **Requires.** Busiest-time, live and down-time answers. ECS existing schedules are read with the Q8 actions (approved, 2.2.0 map role); on an older template the card warns "you may already have a schedule we can't see".
- **Saving.** Simulated with an hour-of-week floor (95th-percentile need over 8 weeks, never below the two-AZ floor) against the present.
- **Pillars.** 0, 0, 0, 0, +2, +1.
- **WA ids.** COST08-BP01, COST08-BP03, SUS02-BP01.
- **Sources.** Scheduled actions; "You can create a maximum of 125 scheduled actions per Auto Scaling group."
- **Confidence.** High with 8 weeks of history; else medium. *#176 review (22 Dec 2026):* the percentiles are taken over the stored hours (30 days today), so M14 stays at most medium until 8 weeks of hours are stored, whatever the profile's history.
- **Steps and IaC.** `AWS::AutoScaling::ScheduledAction` pairs.
- **Rollback.** Delete the actions.
- **safe_without_answers.** No.

### M15 Predictive scaling, forecast-only first
- **Detect.** Stable daily shape, `ramp_5m_p99 ≥ 1.5`, `floor_util ≤ 0.5`, no predictive policy.
- **Requires.** ≥ 24 hours of data (AWS minimum; "two weeks being ideal"); live and down-time answers; ECS forecasts are read with the Q8 actions (2.2.0 map role).
- **Saving.** None shown until the customer has run forecast-only for 7 days and `PredictiveScalingLoadForecast` tracks load within 20% mean absolute percentage error (design parameter). Then the floor is lowered to the M18 level.
- **Pillars.** +1, 0, +1, +1, +1, 0.
- **WA ids.** COST08-BP01, PERF02-BP04.
- **Sources.** "up to the past 14 days"; "it will not scale in to remove capacity"; "at least 24 hours of data"; "Use caution when allowing the maximum capacity to be automatically increased."
- **Confidence.** Medium; high once accuracy is measured.
- **Steps and IaC.** `Mode: ForecastOnly`, later `ForecastAndScale`. `MaxCapacityBreachBehavior` is never increased.
- **Rollback.** Back to forecast-only, or delete the policy.
- **safe_without_answers.** Yes for forecast-only; no for the floor change.

### M16 Warm pool instead of a high floor for slow boots
- **Detect.** Minimum above the M18 floor, no warm pool, and boot time ≥ 300 s (design parameter).
- **Boot time comes from**, in order:
  1. launch-to-InService times from `autoscaling:DescribeScalingActivities` (Q16, approved; 2.2.0 map role);
  2. else the group's configured `DefaultInstanceWarmup`;
  3. else **unknown**. M16 is then listed as "couldn't check how long your servers take to start" and never recommended.
- **Requires.** Live and down-time answers.
- **Saving.** (Present floor − M18 floor) × hours × price − stopped-pool cost (EBS and attached Elastic IPs only).
- **Pillars.** 0, 0, +1, +1, +1, +1.
- **WA ids.** COST08-BP03, PERF02-BP04.
- **Sources.** "With stopped instances, you pay only for the volumes that you use and the Elastic IP addresses attached to the instances."
- **Confidence.** Medium; low with the warmup fallback.
- **Steps and IaC.** `AWS::AutoScaling::WarmPool` with `PoolState: Stopped`.
- **Rollback.** Delete the pool; restore min.
- **safe_without_answers.** No.

### M17 Mixed instances with Spot above an On-Demand base
- **Detect.** ASG with ≥ 2 instances, no mixed-instances policy, Linux, `nonroot_volumes = 0`.
- **Requires.** **Q-A5 = yes.** V-LOCAL-STATE blocks on `unknown`, so with Q-A5 unanswered M17 is hidden from recommendations and listed as "couldn't check: answer question 5". Also V-SPOT and Spot price history (T24).
- **Saving.** Units above the base × hours × (on-demand − Spot P50 of 30-day history, sampled per draw). "Up to 90%" is never used.
- **Pillars.** −1, 0, −1, 0, +2, +1.
- **WA ids.** COST07-BP01.
- **Sources.** Spot fits "stateless, fault-tolerant, or flexible applications"; two-minute warning; "We don't recommend the lowest-price strategy …"; Capacity Rebalancing.
- **Confidence.** Medium.
- **Steps and IaC.** `OnDemandBaseCapacity` = two-AZ floor, `price-capacity-optimized`, ≥ 3 types, `CapacityRebalance: true`, no maximum price.
- **Rollback.** `OnDemandPercentageAboveBaseCapacity: 100`.
- **safe_without_answers.** No.

### M18 Right-size the minimum capacity
- **Detect.** `floor_util ≤ 0.5`.
- **Requires.** Live and down-time answers.
- **Saving.** Simulated with the lower min against the present.
- **Pillars.** 0, 0, −1, 0, +2, +1.
- **WA ids.** COST06-BP02, PERF02-BP03, SUS02-BP01.
- **Sources.** "they cannot decrease the group's desired capacity lower than the minimum capacity"; PERF02-BP03: "A recommendation drawn from a quiet week under-sizes a workload that spikes monthly". For that reason the full tier-H history is used.
- **Confidence.** High with ≥ 90 days; medium with 28–89; not shown with fewer.
- **Steps and IaC.** `MinSize`.
- **Rollback.** Restore `MinSize`.
- **safe_without_answers.** No.

### M19 Graviton for ASGs and Fargate (extends ADR-023 M3)
- **Detect.** x86 ASG with an Arm family priced in the Region; x86 Fargate service (bill usage type).
- **Requires.** Answers given; Linux.
- **Saving.** Units × hours × (x86 − Arm price), with the §4.6 commitment check.
- **Pillars.** −1, 0, 0, 0/+1, +2, +2.
- **WA ids.** COST06-BP02, SUS03-BP04.
- **Sources.** Graviton "up to 20% less" (claim only); Fargate Arm rates.
- **Confidence.** Medium.
- **Steps and IaC.** Launch template override; `runtimePlatform.cpuArchitecture: ARM64`.
- **Rollback.** Revert.
- **safe_without_answers.** No. M19 is evaluated before M17 on the same instances.

### M20 ECS service: right floor and target tracking
- **Detect.** Fixed `desiredCount` and no scalable target, or a minimum above the M18 floor, with `peak_to_mean_h ≥ 1.5`.
- **Requires.** 2.2.0; live and down-time answers.
- **Saving.** Simulated as M13 and M18.
- **Pillars.** +1, 0, +1, +1, +1, +1.
- **WA ids.** COST06-BP03, PERF02-BP04.
- **Sources.** ECS service auto scaling ("Minimum capacity 0 allowed"; scale-in off during deployments).
- **Confidence.** High with Container Insights; else medium.
- **Steps and IaC.** `ScalableTarget` + target tracking.
- **Rollback.** Deregister; restore `desiredCount`.
- **safe_without_answers.** The target-tracking part only.

### M21 Lambda provisioned concurrency: right-size or schedule
- **Detect.** Provisioned GB-s on the bill with `ProvisionedConcurrencyUtilization` Maximum ≤ 0.5 in ≥ 50% of hours, or provisioned concurrency held through `quiet_hour_share ≥ 0.3`.
- **Requires.** Q-A6. "No" allows scheduling only.
- **Saving.** Provisioned GB-s removed × provisioned price − added on-demand GB-s.
- **Pillars.** 0, 0, 0, −1, +2, +1.
- **WA ids.** COST08-BP03, COST06-BP02.
- **Sources.** "You pay for the amount of concurrency you configure …"; "rounded up to the nearest five minutes".
- **Confidence.** Medium until T14.
- **Steps and IaC.** Application Auto Scaling scheduled and target-tracking actions.
- **Rollback.** Restore.
- **safe_without_answers.** No.

### M22 Leave EKS extended support
- **Detect.** Extended-support cluster-hours on the bill (usage type, T19). A secondary check uses `eks_version` against the extended-support version range, which the research read as 1.32–1.34 on 15 Dec 2026 (DC29; refreshed quarterly).
- **Requires.** Nothing.
- **Saving.** Cluster-hours × (extended − standard) from the Price List.
- **Pillars.** −1, +1, 0, 0, +2, 0.
- **WA ids.** COST09-BP01.
- **Sources.** $0.10 / $0.60 per cluster-hour (judge row 17); "A minor version is under standard support in Amazon EKS for the first 14 months after it's released." (research [raw], DC29); upgrade rollback within 7 days (research, DC29).
- **Confidence.** High (bill-based).
- **Steps.** Upgrade one minor version at a time, then node groups.
- **Rollback.** Per the EKS docs (DC29).
- **safe_without_answers.** No.

### M23 Aurora: Standard ↔ I/O-Optimized
- **Detect.** I/O charges > 25% of the cluster's Aurora spend over 30 days (the 25% statement is from the Aurora pricing page digest, DC30), or the reverse when Standard models cheaper.
- **Requires.** Nothing.
- **Saving.** Present Aurora cost − the other configuration on the same quantities.
- **Pillars.** 0, 0, 0, 0, +1, 0.
- **WA ids.** COST07-BP01, COST06-BP02.
- **Sources.** Aurora pricing. "Up to 40%" (DC30) is a claim only.
- **Confidence.** High (bill-based).
- **Steps and IaC.** `StorageType: aurora-iopt1` / `aurora`. Switch frequency DC23.
- **Rollback.** Switch back (DC23).
- **safe_without_answers.** Yes.

---

## 6. Re-platform moves, vetoes and answers

### 6.1 Moves

M30 (EKS → ECS) was cut: it is beyond PRD "basic EKS visibility" on metrics-only data. M33 and M34 moved to §3.4.

Each re-platform move:

- is priced through §4 and gated by §4.9;
- is never `safe_without_answers`;
- carries a "before you move" checklist built from its caveat vetoes;
- rolls back by keeping the old deployment for the dual-run period and switching traffic back (Route 53 weighted routing where the front door changes, as AWS's App Runner guide does).

| # | Move | Detect (screening; each is a unit-testable predicate) | Target | Requires | Pillars | WA ids | Key sources |
|---|---|---|---|---|---|---|---|
| M24 | ASG or EC2 → ECS on Fargate (Express Mode for HTTP) | `platform == 'linux' and not gpu_family and (cpu_p95 <= 40 or floor_util <= 0.5) and units_mean <= 20` | `ecs_fargate`, `ecs_express_mode` | Four answers; **Q-A5 = yes**; R² ≥ 0.5 | +1, +1, 0, 0, +1, 0 | PERF02-BP01, COST05, COST06-BP01 | Decision guide (containers for HTTP services and long-running processes); Express Mode "no additional charge" |
| M25 | ASG, EC2 or ECS → Lambda (spiky, low duty) | `(zero_hour_share >= 0.3 or busy_share <= 0.1) and latency_max_s <= 1800 and platform == 'linux' and not gpu_family` | `lambda_event` + front-door assembly (§6.2) | Four answers; **Q-A5 = yes**; Q-A6 (provisioned concurrency priced if no or unanswered) | +1, +1, 0, −1, +2, +2 | PERF02-BP01, COST05, SUS02-BP01 | "you typically pay less with Lambda at lower traffic volumes"; cold start "from under 100 milliseconds to over 1 second" |
| M26 | Lambda → ECS Fargate / Express Mode (steady) | `busy_share >= 0.5 and zero_hour_share <= 0.05 and quiet_hour_share <= 0.1` | `ecs_fargate`, `ecs_express_mode` | Four answers | −1, 0, 0, +1, +2, +1 | PERF02-BP01, COST05, SUS02-BP04 | "the per-second resource billing of Fargate tends to be more economical for sustained, high-throughput workloads" |
| M27 | Lambda → Lambda Managed Instances (steady, keep functions) | M26 predicate and `lambda_compute_cost_share >= 0.5` (GB-s cost ÷ function cost, from the bill) | `lambda_managed_instances` | Four answers; thread-safety caveat | −1, 0, 0, +1, +1, +1 | PERF02-BP01, SUS02-BP04, COST07-BP01 | "Ideal for steady-state workloads without unexpected traffic spikes"; fee not discounted |
| M28 | ECS Fargate → ECS Managed Instances (large, steady) | `busy_share >= 0.6 and service_vcpu_mean >= 16 and platform == 'linux'` (16 is a design parameter) | `ecs_managed_instances` | Four answers; V-MI-14D | −1, 0, 0, 0, +1, +1 | COST06-BP01, SUS02-BP04 | "Similar to migrating to Fargate, but you retain access to Amazon EC2 capabilities"; 14-day drain |
| M29 | ECS on EC2 or MI → Fargate (low utilisation) | `cluster_cpu_p95 <= 30 and task_size_known` | `ecs_fargate` | Four answers; task sizes from Container Insights `CpuReserved`/`MemoryReserved`, or Compute Optimizer current config (T21, only for opted-in accounts); else couldn't price | +1, +1, 0, 0, +1, +1 | COST06-BP01, PERF02-BP01 | Fargate task sizes, per-second billing |
| M31 | App Runner → ECS Express Mode (status-driven) | `kind == 'apprunner_svc' and bill_cost > 0` | `ecs_express_mode` | Four answers; **exempt from the P10 and payback conditions (§4.9)** | 0, 0, +1, 0, ±, 0 | COST09-BP01, PERF02-BP01 | "we decided to close AWS App Runner to new customers … we do not plan to introduce new features"; Express Mode "preserves App Runner's operating simplicity"; blue/green with Route 53 weights; keep App Runner 24–48 h |
| M32 | Static content → S3 + CloudFront | `(s3_internet_egress_cost > 0 and not cloudfront_in_app) or (amplify_data_served_cost > 0 and amplify_ssr_usage == 0)` (bill usage types) | `s3_cloudfront` | None beyond the bill | 0, +1, 0, +1, +1, +1 | COST04, PERF02-BP01 | "Free for origin fetches from any AWS origin such as Amazon Simple Storage Service (S3)" |
| M35 | DynamoDB on-demand → provisioned with autoscaling | `share_of_hours(rate_p99_minute <= 2 × hourly_mean) >= 0.9` on consumed units | `dynamodb_provisioned` | Live and down-time (throttling risk); confidence ≤ medium until DC9 | −1, 0, −1, 0, +2, 0 | COST07-BP01, COST08-BP02 | Provisioned "billed hourly for provisioned not consumed" |
| M36 | DynamoDB provisioned → on-demand | `provisioned_util_mean <= 0.3 or share_of_hours(throttled > 0) >= 0.05` | `dynamodb_on_demand` | None; V-DDB-SWITCH; confidence ≤ medium until DC9 | +1, 0, +1, 0, +1, +1 | COST08-BP02, SUS02-BP01 | On-demand request-unit pricing (row 39) |

**Confidence** for these moves:

- **High:** the gate passed; ≥ 56 days of tier H; tier F complete; R² ≥ 0.7; no caveat vetoes; all prices resolved; all required answers given.
- **Medium:** any one of those is weaker (28–55 days, R² 0.5–0.7, one caveat), or Lambda memory is derived before T14, or commitment rates are estimated (DC24). All adjustable-quota caveats (X20) together count as one caveat here, so they alone cap at medium and never compound to low; a quota caveat plus any other caveat is low (X20a, #174 review round 2, 22 Dec 2026; `vetoes.confidence_cap`).
- **Low:** otherwise. Low is never a recommendation.

### 6.2 Front-door assemblies for M25

M25 evaluates three assemblies and keeps the cheapest that no veto blocks:

1. the existing ALB with a Lambda target;
2. API Gateway HTTP API;
3. a function URL.

The ALB leaves the workload's cost only in assemblies 2 and 3, and only if the workload is its sole user.

*#177 review (22 Dec 2026):* assembly 1 is offered only when the present has an ALB node; the present's own door (ALB, API Gateway HTTP or REST API) is priced from the node kinds. M25 picks the cheapest assembly before the gates run (calibration, P10, payback, confidence), so a cheaper assembly that later fails a gate is not swapped for a dearer one that might pass. While `node.alb_sole_user` is unread the ALB's cost stays in, and "before you move" says it may go too. Function and door vetoes count once per veto id.

### 6.3 Vetoes

**Semantics.**

- `when` is evaluated with three-valued logic; vetoes are re-evaluated at every break-even k (§4.5). Both kinds of stretch are kept: where a veto blocks and where it is a caveat (with its "before you move" line), so break-even and the report can say "at more than N× today's traffic, ask AWS to raise …". With no demand-driven hard veto left (X20), the caveat stretches carry the k-dependence (#174 review round 2, 22 Dec 2026).
- `true` blocks the option, unless the veto is `adjustable` (X20: an AWS quota the customer can ask to raise), when it is a caveat whose "before you move" line says to ask AWS for the increase. All adjustable-quota caveats together count as one caveat for confidence (X20a).
- `near` (M2): a veto that compares an average with a per-request or per-second limit has a second rule at half the threshold; between the two it is a caveat with its own words (we saw averages; check the peaks).
- `unknown` follows `on_unknown`: `block` ("couldn't check: …") or `caveat` (allowed, confidence capped at medium, listed in "before you move"). A caveat on unread facts never states the rule's fact: it says what we couldn't see and what to check before you move (`unknown_reason`, `unknown_before_you_move`, required on every caveat veto; #174 review round 2, 22 Dec 2026).

| Veto | Applies to | `when` (blocks) | on_unknown | Source |
|---|---|---|---|---|
| V-LAMBDA-TIMEOUT | `lambda_event` | `latency_max_s > 1800` | block | Quotas page 1,800 s (row 1); a test pins 1800, never 900 (row 47 stale guide) |
| V-LAMBDA-TIMEOUT-LMI | `lambda_managed_instances` | sync `> 1800`; async/ESM `> 5400` | block | Row 1 |
| V-LAMBDA-CONCURRENCY | `lambda_event` | `k × concurrency_p99 > 1000` or `k × rate_max_m / 60 > 10 × 1000` (the default 1,000 per account and Region; synchronous RPS = 10 × concurrency); near at half of each | caveat, **adjustable** (X20; #174 review I1, M2, round 2) | Row 3; "Concurrent executions \| 1,000 \| Tens of thousands"; new accounts start lower. True is a caveat: "ask AWS to raise the Lambda concurrency quota … before you move". Its caveat stretch over k gives "at more than N× today's traffic". The account's own quota (`lambda:GetAccountSettings`) is a follow-up |
| V-APIGW-TIMEOUT | `apigw_http`, `apigw_rest` | HTTP `latency_max_s > 30`; REST only when `apigw_endpoint_type == 'edge'` and `> 29` | block (an unread REST endpoint type fails closed: refresh the map) | Rows 32, 33: both "No" in "Can be increased". For an edge-optimized REST API the "before you move" line says AWS lets you switch it to Regional (apigateway-api-migration.html; #174 review round 2). With no REST API yet the endpoint type is `regional` |
| V-APIGW-REST-TIMEOUT | `apigw_rest` | `apigw_endpoint_type in ('regional', 'private') and latency_max_s > 29` | caveat, **adjustable** (X20) | REST quota table: the 29 s can be raised for Regional and private APIs, "but this might require a reduction in your Region-level throttle quota"; the line says so |
| V-PAYLOAD | Lambda sync (6 MB), ALB → Lambda (1 MB), API Gateway (10 MB) | `bytes_per_req_avg > limit`; near at half the limit | caveat (only the average is visible; unread says "we couldn't see how large requests are") | Rows 2, 31, 32, 33 |
| V-LONG-CONN | Lambda, API Gateway assemblies | `nlb_present or apigw_websocket_on_bill or conn_lifetime_est_s > 60 or idle_timeout_s > 60` | caveat | Row 31; Lambda does not fit "persistent network connections" |
| V-GPU | Fargate, Lambda | `gpu_family` | block | Row 12 |
| V-WINDOWS | Lambda, ECS MI | `platform == 'windows'` | block | Row 16 |
| V-WINDOWS-ARM | Arm variants | Windows on Arm | block | Fargate Windows x86_64 only |
| V-FARGATE-SIZE | Fargate | unit > 32 vCPU or > 244 GB | caveat | Row 12 |
| V-LAMBDA-MEM | `lambda_event` | memory per request > 10,240 MB | caveat | Row 3 |
| V-REGION | Any | not available in the Region | block | §3.2 |
| V-PRIVATE | Function URL | `lb_scheme == 'internal'` | block | Row 43 |
| V-LOCAL-STATE | `ec2_on_demand` (Spot variant only), `ecs_fargate`, `ecs_express_mode`, `lambda_event`: so M17 Spot, M24, M25 and M29 (#174 review I5) | source not exempt and (`answers.replaceable != 'yes'` or, for an ASG or EC2 set, `nonroot_volumes > 0 or (single_instance and not in_asg)`). Exempt: Lambda, App Runner and ECS on Fargate (its 20 to 200 GiB of ephemeral storage ends with the task); an ECS service's launch type comes from `launchType` or a FARGATE/FARGATE_SPOT-only capacity provider strategy | **block**, fails closed | Spot fits "stateless, fault-tolerant, or flexible applications"; ECS Docker volumes are EC2-only and bind mounts end with the container. Q-A5 unanswered: "answer question 5"; an ECS launch type we can't map: its own words (the move stays held; a refresh won't tell us). A test catches any future move from servers to a target not covered (e.g. `ecs_ec2`, `eks_ec2_nodes`, `ecs_managed_instances`). Instance-store volumes: follow-up (`DescribeInstanceTypes instanceStorageSupported`) |
| V-COLD-START | `lambda_event` without provisioned concurrency | live and `first_request_delay == 'no'` | caveat (provisioned concurrency is priced in, which clears it) | "from under 100 milliseconds to over 1 second" |
| V-SPOT | Spot | live, down-time = minutes, base < two-AZ floor | block | Two-minute notice; On-Demand for "applications that are fault intolerant" |
| V-MI-14D | `ecs_managed_instances` | singleton task, no load balancer, live, down-time = minutes | block | Row 16 |
| V-CUSTOM-AMI | ECS MI | `ami_owner != 'amazon'` (`ec2:DescribeImages`, already granted) | caveat | Bottlerocket only (row 16) |
| V-NON-HTTP | `ecs_express_mode` | no HTTP(S) front door | block | Express Mode is for "Web applications and APIs" |
| V-THREAD-SAFETY | `lambda_managed_instances` | always unknown | caveat | "thread safety is your responsibility" |
| V-AURORA-PAUSE | any min-0 change (none proposed in S5b; kept for §3.4 re-entry) | Proxy attached, global cluster, logical replication (Aurora PostgreSQL), binlog replication (Aurora MySQL), a zero-ETL integration, Babelfish, provisioned instance, `DatabaseConnections` Minimum > 0 every hour, or live with down-time minutes/hours | block | Row 34; judge §4; every blocker on the auto-pause page (#174 review I4). The four settings are not read yet: the words say "We won't offer this until we read these settings. If you plan it yourself, first check: …" |
| V-DDB-SWITCH | M35, M36 | switched mode within the AWS limit (DC19) | caveat | DC19 |

**The judge's "dangerous to rely on" list, as rules.**

| Judge item | Rule |
|---|---|
| Lambda "15 minutes" | V-LAMBDA-TIMEOUT at 1,800 s and 5,400 s; test-pinned |
| "Up to" Savings Plan / RI percentages; the ECS 17–26% / 52% | No numeric discounts in the schema; held discounts only, with the utilisation check (§4.6) |
| CloudFront flat-rate | In §3.4; never recommended |
| GetMetricData price and datapoint cap | Price List at run time (DC2); plan fits 100,800 per call and 396,000/s (§2.3) |
| Aurora min 0 ACU | No min-0 move in S5b; V-AURORA-PAUSE kept; min 0.5 is not scale-to-zero |
| LMI scale-to-zero and the $160.36 example | 3-instance floor; idle unknown (DC7); example unused |
| Web Functions | In §3.4 |
| ECS MI 14-day / Auto Mode 21-day | V-MI-14D; Auto Mode in §3.4 |
| DSQL | In §3.4 |
| Fargate Windows rate card; Oregon fees | Never used |
| IAM data-bearing actions | §1.3 Deny |

### 6.4 Answers

The four ADR-023 questions gate moves as in ADR-023 §6. S5b adds **two optional questions**, with one rule each.

| Id | Question (as shown) | Answers | Why | Rule |
|---|---|---|---|---|
| Q-A5 | "Can any running copy of this app be replaced at any moment without losing data?" | yes / no / don't know | Whether a server keeps data on its own disk or memory is invisible to settings and metrics. A wrong guess loses data | **M17, M24 and M25 require yes.** "No", "don't know" or unanswered blocks them (V-LOCAL-STATE) |
| Q-A6 | "Can users wait about a second on the first request after a quiet spell?" | yes / no / don't know | AWS: cold starts "from under 100 milliseconds to over 1 second"; no metric shows user tolerance | "No" or unanswered prices in provisioned concurrency (M25), and M21 only schedules |

No language question in v1; Web Functions are in §3.4. `map_group_answer` gains `replaceable` and `first_request_delay` (Amendment A3).

---

## 7. Drift check

**Choice.** Drift recomputes **only what the hourly series supports**. Tier D tops up the hourly series daily. Tier-F features (minute-level bursts, DynamoDB per-second peaks) keep their last weekly value. This is cheaper than widening tier D to 1-minute data (which would multiply datapoints by 60). It is honest because those features move slowly and are refreshed weekly. The report states the date of each tier.

**Job.** `costmap.drift(connection)` runs daily at `53 4 * * *` for connections with the map on and template ≥ 2.2.0. For each confirmed application with a report:

*As built (X8, proposed, BUILT; checked against main 31 Dec 2026).* There is no fixed time and no template check. The drift check runs once a day for each connection, **20 minutes after that connection's profile slot**: 04:00 UTC plus the slot (0 to 239 minutes, spread by connection) plus 20 minutes (`DRIFT_AFTER_SLOT` and `drift_at`, `costmap/jobs.py:51` and `:285`). The profile tick, every 10 minutes from 04:00 to 07:59 UTC, queues each due connection's profile and its drift check together (`profile_tick`, `costmap/jobs.py:318`). It covers AWS connections with the map on and the CloudWatch charge accepted (`PROFILED_CONNECTIONS`, `costmap/jobs.py:111`), in a workspace where deployment advice is on. No template version is checked: on a stack below 2.3.0 (X1) the scaling settings are "couldn't check" (§11). Details under "As built (S5b PR 11)" below.

1. Append tier D (every tier-H query for the last 48 hours: 34 queries for the §2.3 example).
2. Recompute the hourly features on the rolling 28 days.
3. Re-run the simulator, with N = 2,000 and the stable seeds (§4.7), for the present (or the T-present once the customer marks tune moves done) and the top three alternatives. The numbers are the same as a report would produce on the same data, so no tolerance is needed.
4. Compute the margin m = (C_present − C_alt) ÷ C_present.

**State machine** per (workload, option), in `map_drift_state`. Thresholds are design parameters, revisited after the back-test.

```
clear    → watching  when m ≥ +0.10 and P10 saving > 0
watching → crossed   after 7 consecutive days
watching → clear     on any day that fails
crossed  → clear     after 14 consecutive days with m ≤ +0.03
```

The band between entering (+10%) and leaving (+3%) is the hysteresis. A shown recommendation is withdrawn only after 14 consecutive days with m ≤ 0.

**As built (S5b PR 11, plan Task 37, 24 Dec 2026).** `costmap/deploy/drift.py` (pure), `costmap/drift_jobs.py` (the job), migration 0073.

- *When.* Not at a fixed `53 4 * * *`: the profile tick queues each connection's drift check at 04:00 UTC + its slot + 20 minutes (X8), under the profile's run lock in Procrastinate's `mutex` lock mode, so it waits while that connection's profile runs but holds nothing while it waits for its time. It makes no AWS call: step 1 (tier D) and step 2 (the rolling 28-day features) are the day's profile run; the job reads what that run stored. A workload has a reading only with new tier-D data: its profile's `window_h` must end within the last 2 days and after the `data_end` of the item's last step (X16).
- *Numbers.* The contexts are the ones a report builds now (`deploy_jobs._assemble`) and the draws are the report's (`plan.shared_for`, N = 2,000, the stable seeds), so on the same data the margins are the report's numbers. C_present is the P50 monthly cost of the report's own basis, the T-present with every tune move the planner keeps today (§4.4 as amended, X16 DECISION 2); C_alt is the alternative's effective monthly cost (P50) against it. m is quantised once, half even, to `numeric(8, 5)`. A gate that didn't pass gives no reading (S43), and a workload whose numbers can't be worked out (a `ValueError`, or a non-finite amount) gives none while the others are read.
- *Which items.* Per workload, the latest ready report's first three advised (recommended or listed) re-platform options in the plan's order, any option waiting for its saving to hold (`saving_not_steady`, X16), plus any recommendation the check withdrew while the report still lists it (so it can be reinstated). The item id is the option, `<option>/<variant>` with a variant. A row stays until its item is really gone (25b's rule: its workload is in none of the connection's latest ready plans, the workload's plan no longer holds the option, or the option left the catalogue; a paused workload says nothing); a gate-fail day or a top-three reorder deletes nothing. A row whose item those plans still hold but no longer advise (blocked, couldn't price, couldn't check) loses `shown` and its run (back to `clear`; a withdrawal is kept), so when the option is advised again it has to cross before it is recommended (X16).
- *Days.* "Consecutive" counts days with a reading: a day without one is no step, so it neither counts nor breaks a run (fail closed), unless more than 2 days passed since the last step, when the run restarts at 1 (X16; a restart never makes a transition by itself). `clear → watching` on the first passing day; `watching → crossed` on the 7th consecutive passing day; `crossed → clear` on the 14th consecutive day with m ≤ +0.03. Each step also keeps the item's last 28 margins, oldest first (`margins`, 0082; a run restart keeps them across a gap the workload shared, and a gap only the item had, more than 28 days without a step or the reset of an item no longer advised empty them), for X16 1(d)'s swap between two crossed options; the report ignores a window whose last step is more than 2 days old. A second run on the same day, or on the same data, changes nothing (the upsert is guarded on `updated_at` and `data_end`).
- *Withdrawal.* "Shown" (X16 DECISION 3) is sticky: it turns true when a ready report recommends the item, approved or not, and stays true while the item is still advised, until it is withdrawn or crosses again; an item no longer advised loses it (X16). On the 14th consecutive day at m ≤ 0 while shown it is withdrawn, and a report is queued: the report lists the option with `traffic_changed` (before any other reason); its review rows stay live (the option is still in the plan) and a build request on it is marked changed (25b's rules). It stays withdrawn until it crosses again, which reinstates it (approval included, under the same key). A newly crossed item also queues a report (`defer_once`). What the client sees then moves only at the report boundary (X16 DECISION 1).
- *Route and digest.* Both hide what the customer read routes hide, by their own rule (`deploy_views.is_hidden` on the latest ready report with the review setting, #192; S47): an option not in that report, a rejected one (dropped from the pack), and a gated recommendation not approved, including one gated at read time after review was switched off and on again (X16 round 3). The digest names the largest positive saving of a crossed item those routes show, with the gate passed; else, for a crossed item whose review is pending, it says Cloudboosta is checking; else it sends no line. The amount is the exact Decimal in cents, half even.

**Telling the customer.** One line in the weekly email digest (ADR-014: email only), for example: "Your *shop* app's traffic has changed: running it another way would now cost about $X less a month." There is also an in-app badge. There is never an email per event.

**Cost.** Tier D only, plus cached prices (refreshed weekly).

---

## 8. Outside judges and acceptance criteria

These run on staging and the design-partner accounts. Results go to `map_judge_run` and an internal page.

*Staging and the current-version order (#239 follow-up n4, 31 Dec 2026).* #239 made the card read each (service, Region)'s newest-published version, not its newest fetch (§3.2, "Which version is current"). On the first deploy with that order, a staging group whose last run fetched an older version than one already cached switches once to the newest-published version. Refs cached only under the older version then read as couldn't price ("price not cached yet") until their own caller asks again (S5b's daily missing-refs run, the planner's next read), which fetches them under the current version. It heals on that next ask; nothing to do by hand, and a judge run in between reports those refs as couldn't price, never zero.

**(a) Price the present.** Simulator ε against billed list cost (§4.3), last 30 complete days. Pass requires **all** of:

- |ε| ≤ 5% for ≥ 90% of judged applications;
- **≥ 70% of confirmed applications judged** (coverage ≥ 80% of their cost);
- **≥ 20 judged applications in total.**

The 70% stops a pass that excludes the hard cases. 20 applications means 90% tolerates at most two misses; with fewer, one application is worth 5 points or more and the 90% bar means little. Until 20 exist, (a) is "not yet passed", never "passed".

**(a2) Staging round trip** (validates alternative pricing, including the `b × 1769/1024` translation, §4.2). T25:

1. In the staging account, run the same synthetic load (a load generator with a fixed daily shape and spikes) for 7 days on each of **three** deployments of one test service, **each behind its own internal ALB**: A, an Auto Scaling group of arm64 servers; B, the same code as an arm64 Lambda function; C, the same code on Fargate (arm64).
2. Profile deployment A and predict B's and C's cost with the simulator.
3. Compare each prediction with that deployment's billed **compute** list cost for the same days.

*As built (checked against main 31 Dec 2026).* The stacks are in `infra/roundtrip/` (`asg-alb.yaml`, `lambda-alb.yaml`, `fargate-alb.yaml`, each with its own load balancer, `Scheme: internal`); its `README.md` says how the owner runs them (owner action O3) and that C is optional but fits the US$70 budget (FQ5). The judge has the three deployments and the two pairs, A to B (M25, `lambda_event`) and A to C (M24, `ecs_fargate`) (`DEPLOYMENTS` and `PAIRS`, `costmap/deploy/roundtrip.py:154` and `:183`). Both sides count compute lines only: the usage types in `COMPUTE_USAGE_TYPES` (`roundtrip.py:211`; the table under "What the comparison measures" in the README), with the load balancers, public IPv4, data transfer and CloudWatch left out of the prediction and the bill alike (`EXCLUDED_USAGE_TYPES`, `roundtrip.py:226`). The S5b plan numbers this compute-only rule X16, and the README and `roundtrip.py` cite it so; it is not this ADR's X16 (drift at the report boundary). Until 31 Dec 2026 this section said two deployments, with Lambda behind the same ALB as the servers and Fargate only if the budget allowed.

**Pass:** the prediction is within ±15% (design parameter: looser than (a) because it tests a translation between models, tighter than the typical saving we would recommend on; `ROUNDTRIP_TOLERANCE`, `roundtrip.py:150`), and the billed figure lies inside the P10–P90 band. Each pair is judged on its own. A failing pair caps that translation's moves at confidence low (never recommended) until fixed.

*Scope of a pass (#179 review M6, 22 Dec 2026; deliberate).* A pass lifts the cap on the option the stacks ran, (M25, `lambda_event`) or (M24, `ecs_fargate`), for every present that move starts from: an ASG, plain EC2 or ECS source, and x86 as well as arm64. The round trip tests the step from measured load to the target's compute (the `b × 1769/1024` translation and the task-count simulation), and that step is the same formula whatever the source and architecture. The source only changes how `b` is measured, and each present is checked by its own ±5% gate (a) before any move from it is priced. The architecture only changes the rate, and the rates are read from the price list. The round trip checks only the arm64 rates against a bill (the stacks run arm64: B's Lambda and C's Fargate rates are price-checked within 1%); the x86 rates rely on the report's own price check (§4.3) and on the catalogue's tests against real Price List rows (#181), and no bill has yet priced an x86 Lambda or Fargate target (#179 verify N4). Narrowing the lift to ASG/arm64 would leave the other sources at medium with nothing more to test, because a second round trip from EC2 or x86 would exercise the same formula. A failed Fargate run also caps (M24, `ecs_express_mode`) at low, since Express Mode runs on Fargate; a pass does not lift it, because the stacks did not run it.

*Tiered rates in the round trip (#179 verify N1, decided 22 Dec 2026).* Lambda's Arm GB-seconds are tiered (eu-west-2 Price List, read 22 Dec 2026: 0.0000133334 USD up to 7.5 billion GB-seconds a month, 0.0000120001 to 18.75 billion, 0.0000106667 above). The price check's strict rule (§4.3) leaves such a SKU not judged until owner action O5 settles which tier CUR's `pricing_public_on_demand_cost` reports, which would leave B with no verdict. **In the round trip only**, B's GB-seconds are priced at the staging account's monthly tier position with `RateCard.tiered`, on both sides: the position is the connection's GB-seconds billed in the Region earlier in the month than the judged days, the billed GB-seconds priced from that position must match the bill's list cost within 1%, and the prediction is priced at the rate of the same tier. Judged days that cross a tier boundary or span two months are no verdict. Usage by accounts of the billing family that the connection doesn't load is not counted in the position, and the row records the position and this limit. The customer gate (a) keeps the strict rule.

*One pair's problem is that pair's no verdict (#179 follow-up, 22 Dec 2026).* The judge checks A's bill once for the run: an unknown usage type of A, a judged day under A's minimum, commitment cover of A's compute, A outside its Region or another instance type stops the comparison, because A's own check tests every pair. B's and C's bill lines get the same checks (usage types, every judged day at or above the minimum, list cost, commitment cover, Region, C's task shape) inside that pair's own no verdict, so the other pair is still judged and its row records why the first has none. A usage type of B or C that the compute-only lists (`COMPUTE_USAGE_TYPES`, `EXCLUDED_USAGE_TYPES`, above) neither count nor exclude, for example a Lambda free-tier line billed as `Global-Lambda-GB-Second-ARM`, is that pair's no verdict and is never dropped: a dropped free-tier line would understate B's bill. The judge exits 0 only when it judged at least one pair, and 2 otherwise (nothing deployed included).

**(b) Back-test** (reported, **does not gate**). For applications with ≥ 12 months of tier H demand, on real points: the hour the demand's door is known to exist (`features.first_hour`, §2.4) must be at or before the year's first hour (YEAR-DEMAND, 1 Jan 2027). A stored series always starts at its read's start, a year back, whether or not the load balancer existed then, so a door first reported 5 months into the year is `not_enough_history`, never 5 months of zero traffic (with a door 10 days old at the end of month 9 the old rule also fitted the calibration on 18 days of zeros and reported an error of -25.8%, where the same application with its door read all year reads -38.2%). Quiet hours inside the series stay zero; an older and a newer target group start at the older. A door quiet at the year's start reads zero where its target group's healthy hosts, its load balancer's LCUs (a door read at the load balancer) or its queue's depth were read then (review round 1 S2, probe P3: a weekday application whose account was first read on a Saturday would otherwise wait a month for its first back-test). A door with no request in the whole year reads a year of zeros where those series show it was there; with nothing showing it, it is `not_enough_history` (review round 1 N1; main read a year of zeros), and the reason says "no reading shows it was there a year ago". In steady state the store holds about 35 days before the year (hourly points kept 400 days), so a door without such series (API Gateway, CloudFront) has a point before the year unless it had no request for all of them. The steps:

- fit on months 1–9;
- price the present and the chosen option on months 10–12 traffic;
- report the present-model error against the actual bill (out-of-sample), the alternative's model-on-model drift (it was never billed, so this measures traffic change, not price truth), whether the recommendation still holds, and P10–P90 coverage.
- *Which months are compared (decided 22 Dec 2026, #180 re-review 1):* the billed side reads months 10–12 through today's snapshot's (node, resource id) mapping, so a month is compared only when the map can see all of its bill. It is an **allow-list**: every node the snapshot maps bill lines to must be of a kind whose bill id is stable and pass that kind's check, or be a kind the gate never compares (EBS volumes). The list is EC2 instances (the AWS CUR data dictionary names "an Amazon EC2 compute instance" as a `line_item_resource_id`) and Lambda functions (no line of the month under an id of the function the map doesn't know, such as a version or alias ARN). An Auto Scaling group's month also needs its instances in every state never above the instances mapped, because instances that scaled in before the snapshot can't be seen. Round 4 N4: `GroupInServiceInstances` "does not include instances that are pending or terminating", so the count is the stored hourly Maximum of `GroupTotalInstances` ("in service, pending, and terminating") plus `GroupStandbyInstances`, or of `GroupAndWarmPoolTotalCapacity` for a group with a warm pool (EC2 Auto Scaling user guide, CloudWatch metrics for Amazon EC2 Auto Scaling, read 22 Dec 2026). The plan reads them as tier H with the Maximum statistic. They are reported only when group metrics collection is on; without them the month is not compared. *Warm pools from the series, not today's settings (judges follow-up C, 22 Dec 2026; fail closed):* each hour takes `GroupAndWarmPoolTotalCapacity` where its stored series has a point (the larger of it and the group's own counts), whatever the group's settings say now, so a pool removed since still counts; an hour with no point counts `GroupTotalInstances` plus `GroupStandbyInstances`. The pool capacity is read for every group in its first build (a year back) and then daily for a group with a pool now, weekly otherwise, always from where its stored series ends, so the stored range is what was read. A month is `instances_unseen` when any hour lies outside that stored range (never read), when an hour has neither figure, and when the group's settings show a pool now (or weren't read) but the month has no pool point at all (the metric may not be collected: collection is enabled metric by metric). `GroupAndWarmPoolTotalCapacity` is in capacity units ("The total capacity of the Auto Scaling group and the warm pool combined"), so a weighted mixed-instances group (a `WeightedCapacity` other than 1, or settings not read) is always `instances_unseen` in a month with a pool capacity point; without one it is counted in instances (`GroupTotalInstances`). Residual: CloudWatch does not backfill group metrics after a rare service disruption (same page), so a pool point missing in such an hour counts the group's own instances. Reading them needs no new permission (`cloudwatch:GetMetricData`). ECS services, billed under task ARNs that change with every deployment, and every other kind, RDS included (blue/green swaps the instance), are not comparable, each with its reason (`ecs_tasks`, `ids_not_checked`). The text never says the workload wasn't running. *Replacement, not absence (#180 re-review 2):* a month is not compared when an instance the map knows was first billed during or after it (launched or replaced then); an instance billed on only some days, on a stop/start schedule, is the same instance and stays comparable. The first billed day has no upper limit (round 4 N1): a mapped instance has bill rows in the snapshot's period, so one first billed after the year, or with no bill since its start, arrived later and is a replacement. Instances that ran in a month and were gone before the snapshot are seen only for Auto Scaling groups, through the in-service count. *Complete bills only (#180 re-review 3):* a month is compared only when its last day is on or before the last complete bill day (`costs.cost_period`: the newest day is still filling). The judge runs on the 1st at 06:00 UTC, so month 12 is usually left out (`bill_incomplete`) and the present error is scored on months 10 and 11; that month is compared in the next run. *The map must be as new as the month (round 4 N2):* the lines are read through the report's snapshot, and the newest costed snapshot has no age limit, so a month is compared only when the snapshot's cost period ends on or after the month's last day (`map_older` otherwise, compared once the map is refreshed). *Nodes billed outside the mapping (round 4 N8):* an instance or function of the workload that the snapshot maps no bill line to, but whose own id (or a qualified function ARN) has lines in the month, was billed outside the lines read; the present model prices the whole workload (its capacity), not only its mapped lines, so that month is not compared (`lines_not_mapped`). A mapped function without an ARN can't be checked and is `ids_not_checked` (N7).

**(c) Compute Optimizer cross-check** (reported).

- **Opt-in.** Compute Optimizer returns recommendations only for accounts that have opted in (DC33; checked with `GetEnrollmentStatus`). Accounts not opted in are skipped and counted.
- **Actions used** (already allowed by `compute-optimizer:Get*` in 2.0.4): `compute-optimizer:GetEnrollmentStatus`, `GetEC2InstanceRecommendations`, `GetAutoScalingGroupRecommendations`, `GetECSServiceRecommendations`, `GetLambdaFunctionRecommendations`.
  - *Note (22 Dec 2026, PR 12 / #180):* only `GetEnrollmentStatus`, `GetEC2InstanceRecommendations` and `GetECSServiceRecommendations` are called today. The Service Authorization Reference lists dependent actions for the other two: `GetAutoScalingGroupRecommendations` needs `autoscaling:DescribeAutoScalingGroups`, and `GetLambdaFunctionRecommendations` needs `lambda:ListFunctions` and `lambda:ListProvisionedConcurrencyConfigs`. The resource role does not grant them, so Auto Scaling groups and Lambda functions are not read yet and are counted as unread (`kind_not_read`), never as compared. Granting `autoscaling:DescribeAutoScalingGroups` is pending a founder decision; `lambda:ListFunctions` returns environment variables and stays off. No template or IAM grant changes with this note.
- **Resources compared:** EC2 and ASGs (≥ 30 hours of data in 14 days), ECS on Fargate (24 hours; no step or target-tracking policy on both CPU and memory), Lambda (≤ 1,792 MB, ≥ 50 invocations).
- **Reason codes** for every disagreement:

  | Code | Meaning |
  |---|---|
  | `lookback` | Compute Optimizer uses 14 days by default, 93 with paid enhanced metrics |
  | `sampling` | It uses the maximum in each 5-minute interval |
  | `objective` | It sizes; we price |
  | `memory_blind` | No memory metric |
  | `co_excluded` | Outside its coverage rules |
  | `scaling_policy` | Our move changes the policy |
  | `no_claim` | We recommend nothing that saves for it: no sizing claim to compare (counted apart; #180 re-review 4) |
  | `unexplained` | None of the above |

  *Capacity direction (decided 22 Dec 2026, #180 re-review 4):* every move has a capacity direction, `down`, `up` or `none` (`judges.MOVE_CAPACITY`, with a test pinning one per move of the catalogue). Scaling moves that cut the capacity held are `down` (M13, M14, M15, M16, M18, M20; M15 because its saving is the floor lowered to the M18 level once the forecast is trusted, round 4 N5). Pricing moves and re-platforms are `none`, and so is another option. Our direction is the one of what we recommend with a positive likely saving; with nothing such, we make no claim. The order is `co_excluded`, `memory_blind`, `sampling`, `lookback`, then `unexplained` when our direction opposes Compute Optimizer's (we cut and it says under-provisioned, or the reverse), then `scaling_policy` (a policy move where it keeps the size), `objective` (direction `none`), `no_claim`, and `unexplained` for anything left. A real disagreement over a cut floor (M14, M18, M20) is therefore `unexplained` once the checks have run, never `scaling_policy`. *Every recommended item counts (round 4 N3):* when any recommended item of the workload, not only the one with the largest saving, opposes Compute Optimizer's direction, the checks run and the result is `unexplained`; otherwise the top item is judged (Spot on top and a floor cut below it, with Compute Optimizer saying under-provisioned, is `unexplained`, not `objective`).

  **Target:** 0 `unexplained`.
- **Without opt-in:** T21 has no Compute Optimizer task-size source, so M29 relies on Container Insights or is couldn't price.

**(d) No veto violations.** A Hypothesis property test generates profiles, graph attributes, answers (including unknown), Regions, prices and every k on the grid. It asserts:

- no recommended option has a true veto or an unknown `block` veto, at k = 1 or at a reported break-even;
- no closed option is a target;
- no Lambda target has `latency_max_s > 1800`;
- the plan is deterministic.

≥ 10,000 examples per build.

**Pass for S5b = (a), (a2) and (d).** (b) and (c) are reported as they come out, including failures. The PRD 5b exit gate (no move marked safe causes an outage) still applies, and no re-platform move is marked safe.

---

## 9. Data model and migrations

**Rules for every new table** (as ADR-023 §8 and migration 0053 on the S1 branch):

- `tenant_id`; primary keys and indexes **lead with `tenant_id`**;
- composite foreign keys `FOREIGN KEY (tenant_id, connection_id) REFERENCES cloud_connection (tenant_id, id)` (0053 added `UNIQUE (tenant_id, id)` to `cloud_connection`) and, where a snapshot is referenced, `FOREIGN KEY (tenant_id, snapshot_id) REFERENCES map_snapshot (tenant_id, id) ON DELETE CASCADE`;
- `ENABLE` + `FORCE ROW LEVEL SECURITY`, `tenant_isolation` policy;
- app role not the owner;
- listed in `privacy/deletion.py` `TABLES` and the cross-tenant guards (standards S9, S14).

```sql
map_workload (tenant_id, snapshot_id, workload_id text, group_id uuid, kind text
  check (kind in ('asg','ec2_set','ecs_service','eks_cluster','lambda_fn','apprunner_svc','static_site','db')),
  node_ids text[], front_door_ids text[], data_store_ids text[],
  primary key (tenant_id, snapshot_id, workload_id),
  foreign key (tenant_id, snapshot_id) references map_snapshot (tenant_id, id) on delete cascade)

map_scaling_config (tenant_id, snapshot_id, node_id text, source text, config jsonb,  -- allow-listed fields only
  coverage text check (coverage in ('ok','denied','not_called','template_too_old')),
  primary key (tenant_id, snapshot_id, node_id, source),
  foreign key (tenant_id, snapshot_id) references map_snapshot (tenant_id, id) on delete cascade)

map_metric_series (tenant_id, connection_id, metric_key text, period_s int check (period_s in (60, 3600)),
  start_at timestamptz, values real[], fetched_at timestamptz,
  primary key (tenant_id, connection_id, metric_key, period_s),
  foreign key (tenant_id, connection_id) references cloud_connection (tenant_id, id) on delete cascade)
  -- tier H kept 400 days, tier F 15 days; trimmed in the writing transaction

map_profile (id uuid, tenant_id, connection_id, workload_id text, snapshot_id uuid, computed_at timestamptz,
  window_h tstzrange, window_f tstzrange, features jsonb, calibration jsonb, coverage jsonb,
  metrics_requested int, cw_cost_usd numeric(12,6), cw_price_version text, facts_hash bytea,
  primary key (tenant_id, id), index (tenant_id, connection_id, workload_id, computed_at desc),
  foreign key (tenant_id, connection_id) references cloud_connection (tenant_id, id) on delete cascade)

map_cw_budget (tenant_id, connection_id, month date, cap_metrics int, used_metrics int, paused_at timestamptz null,
  counts_skipped boolean not null default false,  -- 0070: the back-test's group counts were left out for the cap
  primary key (tenant_id, connection_id, month),
  foreign key (tenant_id, connection_id) references cloud_connection (tenant_id, id) on delete cascade)
  -- Q17: per-connection monthly CloudWatch read limit (§2.3); used_metrics updated in the same transaction as map_profile

map_option_eval (tenant_id, report_id uuid, workload_id text, option_id text, variant text,
  status text check (status in ('recommended','listed','blocked','couldnt_price','couldnt_check')),
  list_month_usd numeric(18,6), effective_month_usd numeric(18,6),
  saving_p10 numeric(18,6), saving_p50 numeric(18,6), saving_p90 numeric(18,6),
  one_off jsonb, payback jsonb, break_even jsonb, vetoes jsonb, confidence text,
  primary key (tenant_id, report_id, workload_id, option_id, variant),
  foreign key (tenant_id, report_id) references map_report (tenant_id, id) on delete cascade)

map_drift_state (tenant_id, connection_id, workload_id text, option_id text,
  state text check (state in ('clear','watching','crossed')), days_in_state int,
  last_margin numeric(8,5), since date, updated_at timestamptz,
  shown bool not null default false, withdraw_days int not null default 0,  -- plan Task 37 (0073)
  data_end timestamptz not null,  -- the profile window's end at the last step (X16, 0073)
  margins numeric(8,5)[] not null default '{}',  -- the last 28 readings' margins, oldest first (X16 1(d), 0082)
  primary key (tenant_id, connection_id, workload_id, option_id),
  foreign key (tenant_id, connection_id) references cloud_connection (tenant_id, id) on delete cascade)

map_judge_run (id uuid, tenant_id, connection_id, kind text
  check (kind in ('present','roundtrip','backtest','compute_optimizer')), run_at timestamptz,
  options_version text, results jsonb, primary key (tenant_id, id),
  foreign key (tenant_id, connection_id) references cloud_connection (tenant_id, id) on delete cascade)
```

**Retention.**

- Profiles: the last 3 per workload, plus any a report uses.
- `map_metric_series`: as noted in the schema.
- `map_judge_run`: 400 days.
- Reports: the last 6 per application, plus the newest ready one and any report a live review (pending or approved) points to (migration 0071). A live review whose item is really gone is superseded as `withdrawn` at the next report, so it pins nothing; the option is reviewed again if it comes back. Really gone: the workload is not in the plan (as when a group is recreated under a new workload id), or the workload's options no longer hold that option and variant. An option still in the plan but `listed` (or blocked) keeps its row live; `decision_key` includes the status, so an approval takes effect again only under the same key. A workload whose plan has a reason (profile outdated, over the profiling limit, not enough history) has no options that run: its reviews are not withdrawn and its build requests are not marked. Every other run is read as it is, whatever its gate or the review setting: a failed or not-judged gate and review off remove nothing from the plan (options and non-bill moves become `listed`, which keeps their rows and requests), so an item missing from such a plan is really gone, and a not-judged application's recommended bill-based moves (M19, M21-M23) keep their requests checked. *Fix round 3 (23 Dec 2026): round 2 also skipped failed-gate and review-off runs, which left bill-move requests unchecked and made the no-workload case unreachable.* A build request is marked changed when its item is gone, is there but neither recommended nor listed, or its `decision_key` matches the item's key neither as recommended nor as listed (an answer or catalogue change; a listed/recommended flap is not a change). `changed_at` is never cleared when the item comes back: it records that the advice moved once, and the team should see that. *Fix round 2 (23 Dec 2026, #185 verify blocker).* A review and a build request outlive their report: `report_id` is set to NULL (ON DELETE SET NULL), and a review keeps its decision (`decided_by_email`, `decided_at`, `note`). *Fix round 1 (23 Dec 2026, #185 review I3, M6).*

**Reviews and build requests (migration 0071, plan Task 25; decided 23 Dec 2026).** `map_review` and `map_build_request` are the plan's tables with one change: the plan's UNIQUE over (group, workload, option, variant, `decision_key`) is a partial unique index over the live rows (pending, approved). A saving that moves beyond the re-gate threshold keeps its `decision_key`, so the superseded row and the new pending row share it. `map_report.pack` stores the customer evidence pack (review I5). `tenant.narrative_enabled` (default on) and `tenant.narrative_real_names` (default off) are the admin's switches (X2). `app_deploy_reviewer()` (`app.deploy_review = 'on'`) gates the staff policies `deploy_review_read` (SELECT on the review inputs) and `deploy_review_write` (UPDATE on reviews and build requests only).

**Review routes (plan Task 27, migration 0074; 24 Dec 2026).** The report job writes each option row's `decision_key` and `review` (`rejected` for a recommended option whose rejection stands under its key, whatever the review setting; else `approved` or `pending` for a recommended option that needs review, from the same decision as the customer pack; NULL otherwise) and the report's label legend (`map_report.legend`). The customer routes hide everything the pack hides, and more at read time (the gate below covers a report made with review off once review is on again): a hidden row keeps only what names it (option, title, move, variant, status), every number, plan and wording field is null, and its detail and break-even answer 404. A listed or blocked option shows its own figures with no review mark, even while an older approval of it stays live. **The gate fails closed (#192 review).** A recommended row is gated when the report asked for review *or* the review setting is on now, and a gated row shows only with a stored `approved`. So switching review off reveals nothing until the next report, and switching it on hides a report made with it off at once: the options list, detail, break-even and the report (its `why:` sections and break-even facts). When the read-time gate changes anything in the stored pack, every stored section of the report, the summary and each `why:` alike, falls back to template wording from the gated pack, since any of them may quote what is hidden now (a `why:` may name another part's figures), and the report's `modelId` is null, as it is whenever no section shown is Claude's. A row needing review with no stored `review` (a report from before 0074) stays hidden whatever the setting. Reports are made again after each daily profile run; no hook re-queues them when the setting changes, and the read-time rule covers the gap. Staff (platform admin with MFA, through `analytics_staff`) read the queue, a review's figures and the stored wording, and approve or reject (a note is required to reject). Names are read in each workspace's own scope, with a fixed number of queries per workspace (`= ANY(:ids)` for groups, snapshots and workloads), and every read and decision is written to that workspace's audit log, the views and decisions also to the platform chain (workspace first). The workspace's row of a decision records the decision, the item and what the customer now sees (`shown`: "Reviewed by Cloudboosta" or "Not recommended after Cloudboosta's review"); the staff note goes in the platform chain only. A decision is recorded only while the review is pending and the latest ready report recommends the option under the review's `decision_key`; otherwise the route answers 409 and changes nothing. Approving or rejecting queues the report again, so the next report shows the figures or the rejection on every screen. The queue lists a pending row only while the latest report recommends the option under the review's key and still asks for review (`review_needed`); other pending rows stay live but out of the queue. **A rejection stands under its key, whatever the review setting.** With review on, while a rejected row has the option's key and the saving hasn't moved past the re-gate threshold (and no live review holds under the key), the report job makes no new pending row and stores the option's `review` as `rejected`; a saving moved past the threshold opens a new pending review under the same key, so staff decide again. With review off nobody re-checks, so **the newest decided review under the option's current key decides**, whatever the saving does: decided means rejected or approved, an approval later superseded or withdrawn included, and newest is by `decided_at`, then id; a pending review, or one superseded before a decision, doesn't count. If that review is a rejection the option is refused (`review` `rejected`) until the key changes; if it is an approval, or there is no decided review, it isn't. The read routes hide a `rejected` row whatever the setting. The customer then reads "Not recommended after Cloudboosta's review" on the option with no figure (its detail and break-even answer 404), and the report leaves it out of its recommendations and names it under other ways ("Cloudboosta reviewed moving web service 1 to ECS on Fargate and doesn't recommend it."); it isn't in the queue. A new key queues it again. *Showing a rejection to the customer is founder-changeable (the alternative is to show it as still being checked); decided here so the customer isn't told a check is under way when it has ended.* *#192 follow-up (24 Dec 2026), three more founder-changeable decisions: (1) a rejection stands whatever the review setting, since switching review off (FQ1: once judges (a) and (a2) pass) is a judgement on the planner, not on an option Cloudboosta has looked at and turned down; the alternative is that switching review off releases every rejection at the next report. (2) Rejecting queues the report, as approving does, so the customer reads the rejection without waiting for the daily profile run. (3) When the read-time gate changes the stored pack, all stored wording falls back to template text, not only the summary; the alternative is to validate each stored section again against the gated pack and keep those that pass, which keeps Claude's wording more often at the cost of a second validation path. (4) With review off, the newest decided review under the option's current key decides, so a saving that moves past the re-gate threshold doesn't release a rejection (only a new key, or a later staff approval under the key, does), and an older rejection never beats a newer approval, even one superseded or withdrawn since (#204 review): with review on that move opens a re-check, so staff decide again, but with review off nobody would, and releasing it would quietly undo a staff decision, usually made for reasons a bigger saving doesn't change (the application can't run on that service, long-lived connections, licensing); the alternative is to release it on the move, as the review-on threshold does.* The break-even view's 12-week traffic range is the report's stored range (§4.5.1); the six-month trend is the profile's trend carried six months on. **Report rows and legend (PR 10b review, 24 Dec 2026).** Each "What we couldn't see" row of the report view carries its stable key (§11's key, the S4 `CouldntSee.key`, never a wording variant such as `scaling_settings_yet`): the report stores only keys, so the web finds the live row's "how to let us see more" by key, for older reports too. The over-limit row ("2 more parts of this application") is kept, counted from the stored plan's over-limit workloads (the same `map_workload.over_limit` rows the facts counted). The legend is rows of label and name (with the range legend apart), so a name with ". " in it stays one name; the label and marker contract is unchanged.

**Build requests (plan Task 28, migration 0077; 24 Dec 2026; FQ3 = (a)).** A member asks Cloudboosta to build one plan item of the application's latest ready report, named by its `plan_item_id` (the option's id, `option/variant` with a variant, or the tune move's id; the id reviews and the pack use). Only advice we give now can be asked for: the item must be one of the workload's options or tune moves in the report's stored plan, what the customer reads (the workload's present setup has a report row but isn't advice, so it answers 404 like any item not in the plan), and recommended or listed (409 when it is there but not advised, and when the daily drift check withdrew it: it stays listed with `TRAFFIC_CHANGED`, and the report job marks a request on it changed; that answer has its own code, `build_withdrawn`, and says what the row says: the traffic changed, so we no longer recommend it). An option Cloudboosta rejected under its current key answers 409 too, whether the report row already says so (the customer reads "Not recommended after Cloudboosta's review") or staff rejected it since: the decision counts at once, not only after the next report, and only while it is the option's newest review under that key (a rejected option re-checked after its saving moved can be asked for again while being checked and once approved). A staff decision is read only while the report row is pending, since staff decide only pending reviews; for any other row the request follows what the row says, with review off too, where the row says `rejected` while a rejection stands under the option's key (#192 follow-up). **A recommended option still being checked by Cloudboosta may be asked for**, as the plan says: the customer already sees the row and its title, the request records interest, its answer carries no figure, and the staff screen shows the figures to staff only; refusing it would only delay the conversation the request is for. The request keeps the item's `decision_key` as the report stored it (0074 for an option, 0077 adds it to each tune move row), and the report job's existing step 2 marks it `changed` when the advice moves, including when Cloudboosta rejects the option asked for, never on a daily profile or weekly price refresh. One open or contacted request per item: asking again answers the existing request (200) and records, audits and emails nothing; the application's group lock serialises two requests for one item, and 0077's partial unique index `map_build_request_one_open` (tenant, application, workload, item, while the request isn't closed) backs it: a request that loses a race answers like a repeat. Each new request is audited in the workspace's log (`costmap.build_requested`) and, once committed, every `platform_admin_emails` address gets an email whose subject is "New build request" and whose body is two lines, `Request <id>` and the staff link, with no workspace, application, resource name, option or amount (S48); `costmap_build_request_email` turns the email off (requests are still recorded and listed). Staff (platform admin with MFA) list requests (the open and contacted ones by default, oldest first; closed ones newest first; each row's `id` is the request's id, as in the customer's answer; names read with a fixed number of queries per workspace, the audit rows written after every read), open one and mark it contacted or closed; each list, view and change is written to the workspace's audit log, the views and changes also to the platform chain (workspace first). A closed request stays closed; the team may ask again. Nothing is sent to AWS (AC8).

**When a build request was contacted and closed, and by whom (migration 0096; 25 Dec 2026).** `map_build_request` records `contacted_at` (when staff marked it contacted), `closed_at` (when staff closed it) and `closed_by_email` (the closing staff member's sign-in email, as `map_review.decided_by_email` records who decided a review). The staff route sets them in the same UPDATE that changes the status, at that statement's time (`statement_timestamp()`, so a change that waited for the row lock can't predate the one before it); open to closed leaves `contacted_at` empty, and since a closed request stays closed neither time is ever overwritten. Checks allow a time only with its status, who closed only with when, and a close no earlier than the contact; there is no backfill, so requests contacted or closed before 0096 keep NULL (not recorded; one contacted before 0096 and closed after shows no contact time). The app role's table-level UPDATE from 0071 covers the new columns. The staff list, the request by id and the change's answer carry `contactedAt`, `closedAt` and `closedByEmail`. Customers don't get these three in any build-request answer (the customer's answer is unchanged), and the new columns never appear in a customer answer. Their workspace audit log does show each status change (`costmap.build_request_updated`) with its time and the staff member's name and email, as for every staff action since 0041 (`app_user_visible`, support-access transparency); that entry's payload is the status and the item only.

**Pack and wording contract (#185 review fix round 1, 23 Dec 2026; Task 26 builds on it).** Every label carries its number ("database 1", "web service 2"; never bare), so a label can't be an ordinary word. The wording cites a part only as a marker, `[[database 2]]`; `restore` (real names allowed) replaces a marker whose text is exactly a label and nothing else: words outside markers are never touched, and a marker that names no label stays as written for the validator to reject. Each pack item carries its `item_id` (the option id, `<option>/<variant>` with a variant, or the move id), the id reviews and build requests use, so `P-` ids and plan items map one to one; a break-even fact is per option and variant (`F-breakeven-<slug>-<option>-<variant>`). Numbers are the Task 26 formatters' strings (`fmt_money` "$1,234.56"; `fmt_range` "$40 to $95 a month, likely $70", whole dollars only when every value rounds to $10 or more, else cents throughout; `fmt_payback`, `fmt_months` with "under 0.1 months" and "doesn't pay back"; `fmt_pct`, `fmt_number` (three significant figures, never scientific notation), `fmt_days`, `fmt_k`, `fmt_weekend`); NaN and infinity are refused. `cpu_avg` is already a percentage, shares are 0 to 1, and `weekend_ratio` reads "30% more at weekends". Approvals and rejections are written by Task 27's staff routes, which must also write them to `audit_log` (the platform audit chain).

The changes to existing tables are listed under "Amendments to ADR-023".

## 10. Jobs, API and screens

### Jobs (Procrastinate, queue `costmap`)

Every job sets the tenant context per connection inside its transaction (standards S10) and builds AWS clients from that tenant's `AssumedSession` per Region, never shared (S6).

- **`costmap.scaling(snapshot)`.** Runs after `costmap.discover`. Reads §1.2 with the map role (`CloudopticsMapReader`, Q15). AccessDenied is recorded as coverage `template_too_old`.
- **`costmap.profile(connection)`.** Daily. Tier H full on the first build, tier D daily, tier F weekly. `defer_once` key `costmap-profile:{connection_id}`. Time-bounded; on failure the previous profile stays readable (S16).
- **`costmap.drift(connection)`.** Daily, 20 minutes after that connection's profile slot.
- **Starter volume (Q17).** One scheduler tick defers each connection's profile at a slot spread across a 04:00–08:00 UTC window by a stable hash of `connection_id` (design parameter), not all at 04:33. The worker runs at most N `costmap` jobs at once (design parameter, set from staging load tests), and `defer_once` keeps one queued profile per connection. Reads also stay within the per-connection monthly limit and workload ceiling (§2.3).
- **`costmap.report(group)`.** ADR-023 job; now also writes `map_option_eval`.
- **`costmap.judge(connection)`.** Monthly. Staging and design partners only (feature flag).
- **Our-account jobs:** `catalogue.verify_prices` (weekly), `catalogue.freshness` (daily), `pricing.spot_history` (daily).

### API

| Route | Access |
|---|---|
| `GET /v1/tenants/{t}/map/applications/{g}/profile` | Viewers and up |
| `GET …/map/applications/{g}/options` | Viewers and up |
| `GET …/map/applications/{g}/options/{workload}/{option}/break-even` | Viewers and up |
| `GET …/map/applications/{g}/drift` | Viewers and up |
| `PUT …/map/applications/{g}/answers` | Members and admins (accepts the two new fields) |
| `POST …/map/applications/{g}/moves/{move}/done` | Members and admins (records only; changes nothing in AWS) |
| `PATCH /v1/tenants/{t}/settings` (`engineer_day_cost`) | Admins |
| `PUT /v1/tenants/{t}/connections/{c}/map/cloudwatch-limit` (raise this month's read limit, Q17) | Admins |

**Route rules** (standards S11–S13):

- Every route checks `{g}` belongs to the caller's tenant, that `{workload}` belongs to `{g}`'s latest snapshot, and that `{option}` and `{move}` exist in the report.
- RLS is the second layer.
- There is a cross-tenant test per route.
- Responses carry allow-listed fields only.
- Connect-invite sessions are refused.

### Screens

Plain words, WCAG 2.2 AA, text alternatives for charts, "couldn't check" never "missing".

1. **How it runs.** Weekly-shape heat grid, rate distribution, busy share in words, scaling settings read, what we couldn't check, and the CloudWatch charge.
2. **Tune what you have.** M13–M23 cards; "mark as done".
3. **Other ways to run it.** Comparison table (cost at today's traffic with P10–P90, saving, effort, payback, confidence, status). The row detail has the break-even chart with "your traffic today" and hatched "not possible here" stretches, plus "before you move". A short "Other AWS options we know about" list from §3.4, each with its reason (Q13).
4. **Answers.** Four plus Q-A5 and Q-A6, each with a "why we ask" line.
5. **Settings.** Team day rate.

### Report sections added to ADR-023 §10.6

These go between sections 3 and 4.

- **4a. How it runs.** Profile with fact ids and tier dates.
- **4b. Tune what you have.**
- **4c. Other ways to run it.** Comparison, break-even, payback, list and effective bases, stranded and unused commitments, the "why not" for every option.
- **Appendix (added).** Model checks: this application's ε, Price List, options and vetoes versions, Monte Carlo N and seed rule, Compute Optimizer agreement.

A recommended re-platform move is drawn in the optimised diagram as a graph transform.

**Validator** (ADR-023 §10.4, extended): P10/P50/P90, k*, effort and payback must match the pack exactly, and option and veto ids must exist. Money, percentiles, break-even and payback are always rendered from the plan.

## 11. "What we couldn't see" additions

*As built (X1):* each "Update to 2.2.0" below is version 2.3.0 in the code: the rows say "We read these with the map on and access version 2.3.0 or later", with the link "Update Cloudoptics access to 2.3.0" (`costmap/deploy_couldnt_see.py:66` to `:68`).

| Item | How to let us see more |
|---|---|
| Scaling settings (template below 2.2.0) | Update to 2.2.0 with the map on |
| Profiles paused this month | An admin raises the monthly CloudWatch read limit |
| Workloads over the profiling limit | Not offered; the most costly workloads are profiled first |
| ECS schedules and forecasts | Update to 2.2.0 with the map on (Q8) |
| Lambda Managed Instances limits | Update to 2.2.0 with the map on (Q9) |
| Server start-up time | Update to 2.2.0 with the map on (Q16) |
| Lambda memory, runtime, timeout | Not offered (ADR-023 Q2); memory derived from the bill |
| Kubernetes autoscalers | Q12 (future) |
| Server memory use; ECS task sizes on EC2 | CloudWatch agent / Container Insights (customer's choice, extra cost) |
| Largest request size, connection lifetimes | Not available from metrics; "before you move" checks |
| Compute Optimizer comparison | Customer opts in to Compute Optimizer |

## 12. Stages (PR-sized)

| Stage | Scope | Acceptance criteria | Checks |
|---|---|---|---|
| **S5b.1 Permissions, settings, list cost** | 2.2.0 map role (`ScalingConfiguration`, Deny with exact Lambda names, StackSet), CI guards, `costmap.scaling`, `map_scaling_config`, `list_cost_usd` (A1) | Policy matches §1; no Allow matched by a Deny; allow-list hook passes; resource and billing roles unchanged from 2.0.4; Lambda exact-name test passes against the pinned reference JSON; billing-only and map-off connections unaffected; a fixture with `userData` proves it is never fetched | T11, T13; DC25–DC28 |
| **S5b.2 Profile** | Planner and packer, token bucket, series, features, calibration, Lambda memory, CloudWatch cost, monthly read limit, workload ceiling | Property test: ≤ 100,800 datapoints and ≤ 500 queries per call; tiers within retention; features match fixtures; absent-data rules; no plan exceeds the remaining monthly budget, and reaching it pauses tiers D and F and keeps the last profile; job start times spread across the window | T12, T14, T16, T22, T23; DC2, DC12, DC14 |
| **S5b.3 Catalogue** | Schema, `vetoes.yaml`, `facts.yaml`, §3.3 entries, §3.4 table, resolver, Spot history, freshness CI, weekly and quarterly checks | Every §3.3 entry sourced and ≤ 120 days; no numeric price; factor-in-quote check; App Runner closed with successor; unresolved price → couldn't price | T17, T24; DC1, DC7, DC17, DC18, DC21, DC32 |
| **S5b.4 Simulator and gate** | `simulate()`, present configs and emulation, price check, ε gate, coverage, judge (a) harness | Price check ≤ 1% on fixtures; ε computed from configured settings (a test proves observed `units_h` is not used outside calibration); gate suppresses re-platform for failing apps | T13, T15, T18, T19, T21; DC33 |
| **S5b.5 Stay and tune** | M13–M23, "mark done" | Detect and saving match fixtures; answer gates; M16 degrades on templates below 2.2.0; M19 before M17 | DC13, DC19, DC23, DC29, DC30 |
| **S5b.6 Money** | Monte Carlo with common random numbers and stable seeds, grid scan + bisection, commitment utilisation check, payback with "never", day rate | Golden test to the cent; identical plan bytes for identical facts; no "up to" reachable; fees never discounted; unused Savings Plan share counted; dual run = alt only | DC22, DC24 |
| **S5b.7 Re-platform and vetoes** | M24–M29, M31, M32, M35, M36, assemblies, veto engine at every k, Q-A5 and Q-A6 | **Judge (d)** ≥ 10,000 examples, zero violations; V-LAMBDA-TIMEOUT pinned at 1,800 and 5,400 | DC9, DC11 |
| **S5b.8 Report and screens** | 4a–4c, appendix, charts, validator | Numbers trace to the pack; fallback tested; axe clean | |
| **S5b.9 Drift** | Job, state machine, digest line, badge | Enter, flap suppression, exit, withdrawal tests; stable seeds give identical results on unchanged data | |
| **S5b.10 Judges** | (a) with minimums, (a2) round trip, (b), (c), acceptance page, C1 form | **(a)** and **(a2)** and **(d)** pass; (b) and (c) reported in full | T25 |

### Real-account tests (staging and two design partners)

| Test | What it checks |
|---|---|
| T11 | 2.2.0 on staging: the ten map-role actions work, and the seven denied `GetFunction*` actions are refused; no user data in responses; a billing-only stack sees no change; StackSet members follow |
| T12 | `GetMetricData` with 5 × 20,160 and 11 × 8,760 datapoints returns no `NextToken`; how the bill counts metrics |
| T13 | Free-tier usage in FOCUS `ListCost` (Lambda, CloudFront, CloudWatch) |
| T14 | Lambda `FunctionName` dimension; derived memory within 5% of the console on 3 functions |
| T15 | Fargate `line_item_resource_id` form; vCPU and GB usage types |
| T16 | Connection-lifetime estimate against a known WebSocket and a short-request service |
| T17 | Price List service codes, usage types and filters for every §3.3 driver, CloudWatch `GetMetricData`, and instance vCPU and memory attributes |
| T18 | Aurora serverless capacity fields; RDS Proxy targets; global cluster membership |
| T19 | EKS extended-support usage type against `DescribeCluster.version` |
| T20 | `DescribeScalableTargets` and `DescribeScalingPolicies` for ECS, DynamoDB, Lambda provisioned concurrency, Aurora replicas |
| T21 | Compute Optimizer `GetECSServiceRecommendations` returns current task CPU and memory (opted-in account) |
| T22 | `units_h` fallback order with ASG group metrics off |
| T23 | App Runner CloudWatch namespace and dimensions |
| T24 | `DescribeSpotPriceHistory` from our account gives AZ IDs usable against the customer's |
| T25 | Round trip (a2): same synthetic load for 7 days on an ASG, a Lambda function and Fargate, each behind its own internal ALB (`infra/roundtrip/`); Lambda's and Fargate's predicted cost against their billed compute list cost (§8 (a2), *As built*) |

### Documentation checks

| Check | What it settles |
|---|---|
| DC1 | App Runner closure date (row 15) |
| DC2 | GetMetricData rate, Price List against pricing page (row 24) |
| DC3 | CloudFront flat-rate Pro and Business prices (row 37) |
| DC4 | Aurora DSQL prices and idle (row 41) |
| DC5 | Lambda Arm rate and duration tiers |
| DC6 | Web Functions idle billing; Savings Plans coverage of Web Functions and MicroVMs |
| DC7 | Lambda Managed Instances scale-to-zero billing |
| DC8 | ACU-to-memory equivalence (re-entry of M33/M34) |
| DC9 | DynamoDB consumed units against request units; hourly Maximum of 1-minute metrics |
| DC10 | ECS Express Mode quotas |
| DC11 | API Gateway WebSocket durations; function URL payload limit |
| DC12 | 396,000 datapoints/s quota scope; paginated-call billing; how percentile statistics count |
| DC13 | Best-practice ids under COST05, COST04, REL07 |
| DC14 | ALB `NewConnectionCount`; Lambda dimensions; HTTP API and DynamoDB namespaces |
| DC15 | Fargate Spot price source |
| DC16 | T-family credit rate and baselines |
| DC17 | ALB LCU thresholds (row 30) |
| DC18 | HTTP API 512 KB metering |
| DC19 | DynamoDB mode-switch limits; autoscaling default target (0.7) |
| DC20 | ElastiCache serverless ECPU metric |
| DC21 | Cross-AZ transfer rate (settled 26 Dec 2026: `DataTransfer-Regional-Bytes`, both sides, §3.3) |
| DC22 | RI size flexibility; RDS RI and Aurora serverless |
| DC23 | Aurora storage-configuration switch frequency |
| DC24 | Savings Plans rates per service (Savings Plans price list) for the utilisation check |
| DC25 | Response fields of the review-added Deny actions (`ecs:DescribeTasks`, `lambda:GetLayerVersion`, `apprunner:DescribeService`, `amplify:GetApp`, `batch:DescribeJobDefinitions`, `elasticbeanstalk:DescribeConfigurationSettings`, `lightsail:GetContainerServiceDeployments`) |
| DC26 | `application-autoscaling:DescribeScheduledActions` and `GetPredictiveScalingForecast`: response fields (Q8; existence and access level checked 15 Dec 2026) |
| DC27 | `lambda:GetFunctionScalingConfig`: response fields (Q9; existence and access level checked 15 Dec 2026) |
| DC28 | `autoscaling:DescribeScalingActivities`: response fields (Q16; existence and access level checked 15 Dec 2026) |
| DC29 | EKS extended-support version range; 14-month standard support; 7-day upgrade rollback |
| DC30 | Aurora I/O-Optimized "25%" rule and "up to 40%" wording |
| DC31 | ALB quotas (100 rules, 100 target groups, 1,000 targets) and NLB 350 s idle timeout, if they enter a veto |
| DC32 | "1,769 MB = 1 vCPU" on the Lambda quotas page |
| DC33 | Compute Optimizer opt-in requirement wording |

**C1 effort calibration.** Design partners report actual days; ranges revised quarterly.

## Amendments to ADR-023

| # | ADR-023 section | Change | Reason |
|---|---|---|---|
| A1 | §5, §8 (`cost_resource_daily` "unchanged"; `map_cost`) | Add `list_cost_usd numeric(18,6) null` (FOCUS `ListCost`, already computed in `ingestion/aggregate.py`) to `cost_resource_daily` and `map_cost` | The gate compares list with list; `EffectiveCost` alone would mix in the customer's discounts |
| A1b | Backfill of A1 | **Forward-only by default.** For earlier months, a one-off re-ingest through the existing reload path (`ingestion/reload.py`), only where the export files are still in the customer's bucket | We keep no copy of our own unless the optional `normalised_dir` is set, and the export bucket our setup creates expires files after 400 days (reused buckets may differ) |
| A2 | §2 (map role) | Template 2.2.0: the map role gains `Sid: ScalingConfiguration` (§1.2); its Deny entry `lambda:GetFunction*` becomes the exact names of §1.3, and the other §1.3 entries are added. The resource role is unchanged | D2 as placed by Q15; Q9 needs `lambda:GetFunctionScalingConfig` allowed; a role that gains reads should also state what it never reads |
| A2b | Q4 (plan) | The map, and S5b with it, is included from the Starter plan (Q17). ADR-023 Q4 notes the PRD puts the map in Growth; PRD v2 §7 (Plans table, Growth row: "application cost map") needs a separate amendment | Q17 |
| A3 | §4, §8 (`map_group_answer`) | Add `replaceable` and `first_request_delay` | Q-A5, Q-A6 |
| A4 | §8 (`map_report`) | Add `options_version`, `vetoes_version`, `profile_ids`; `plan.method` records numpy version and Monte Carlo N | Reproducibility |
| A5 | §10.1 (GetMetricData cost) | Remove the hard-coded "$0.01 per 1,000 metrics" and the "$0.0024 per report" figure; price from the Price List at run time; add the datapoint cap and 396,000/s quota | Judge row 24 and §3 |
| A6 | §10.1 (metrics window 14 days at 1 hour) | S5b workloads use tiers H, F and D (§2); M1–M12 keep their window | Shape and back-test need more history |
| A7 | §10.3 (planner conflict order) | After ADR-023's order: S5b tune moves, then re-platform moves against the tuned present | No double counting |
| A8 | §10.3 (`facts_hash`) | Also covers profile, options and vetoes versions, Price List versions | Reproducibility |
| A9 | §10.4 (validator) | Adds P10/P50/P90, k*, effort, payback, option and veto ids | New numbers in the report |
| A10 | §10.6 (report sections) | Adds 4a–4c and the model-checks appendix | §10 |
| A11 | §11 (couldn't see) | Adds the §11 rows | §11 |
| A12 | §12 (tests) | T11–T25, DC1–DC33 | §12 |

## Consequences

- **Priced against the customer's own bill.** Customers learn whether the way they run an application fits it, priced against their own bill and traffic with the uncertainty shown. When the simulator cannot reproduce today's bill, re-platform advice is withheld rather than guessed.
- **Tune moves come first**, and re-platform savings are measured against the tuned present.
- **Savings Plans are handled realistically.** Moving to a cheaper option can waste part of a Savings Plan, and that is counted.
- **One more template update (2.2.0)**, for map customers only. Billing-only customers see no permission change (Q15).
- **CloudWatch charges** of about a cent per application per month, shown as an exact figure before the first run (Q14) and capped per connection each month.
- **More volume from Starter (Q17).** Per-connection read limits, a workload ceiling, staggered start times and a concurrency cap on the `costmap` queue keep it bounded; the price is that some Starter workloads are profiled later or paused for the month.
- **A narrower option list.** Many 2026 options are listed but not assessed (§3.4). That is less exciting, but every number shown is priced.
- **EKS advice is limited** to extended support.
- **Upkeep:** a weekly price check, a quarterly re-verification and C1 calibration. Stale §3.3 entries fail CI.
- **Design parameters are explicit** and will move with the back-test, (a2) and C1. Each change bumps `options_version`.
- **The judges need enough applications.** (a) cannot pass until 20 applications are judged, and (a2) needs staging spend for a week of synthetic load on two or three deployments.

## Alternatives rejected

- **Compute Optimizer alone.** No scaling-policy or deployment-model comparison, 14-day default lookback, coverage exclusions, and customer opt-in required. Used as judge (c).
- **An LLM choosing architectures.** PRD §9; not reproducible.
- **Flow logs, tracing or log reads.** PRD §9; customer cost; `logs:*` returns data.
- **Hard-coded rate cards; "up to X%" as savings.** Judge.
- **A fixed break-even utilisation.** AWS states none; ours is computed per workload.
- **Pricing the present from observed capacity.** It would match the bill by construction and say nothing about the simulator that prices alternatives (review C1).
- **Applying a held discount to all alternative usage.** It ignores that a Savings Plan is a fixed hourly amount (review C2).
- **EKS → ECS re-platform.** Beyond basic EKS visibility on metrics-only data (review I12).
- **1-minute drift data.** 60× the datapoints for features that move slowly; weekly tier F suffices.
- **Kubernetes API access now.** D3; Q12.

## Decisions (15 Dec 2026)

The founder's answers to the questions raised in review. The design above already reflects them.

- **Q8. ECS scaling schedules and forecasts:** yes. `application-autoscaling:DescribeScheduledActions` and `GetPredictiveScalingForecast` on the map role in 2.2.0.
- **Q9. Lambda Managed Instances scaling limits:** yes. `lambda:GetFunctionScalingConfig` on the map role, with the map role's Deny changed to exact names (§1.3).
- **Q10. Two optional questions per application (Q-A5 replaceable, Q-A6 first-request delay):** yes to both; no to the programming-language question.
- **Q11. Team day rate:** no default. Payback appears only after the customer enters a rate; until then effort is shown in days.
- **Q12. (Future) Read access inside a customer's Kubernetes cluster:** decide after design partners report how many run EKS.
- **Q13. Show the AWS options we know about but don't assess:** yes, as a short list under the comparison, each with its reason.
- **Q14. CloudWatch charge on the customer's bill:** yes, with the exact figure, computed from their actual plan, shown in the opt-in dialog before the first run.
- **Q15. Where the scaling-setting reads live:** the opt-in map role. All six D2 reads plus the Q8, Q9 and Q16 actions go on the map role in 2.2.0; the resource role gets nothing new.
- **Q16. Auto Scaling activity history:** yes. `autoscaling:DescribeScalingActivities` on the map role.
- **Q17. Plan:** S5b is included from the **Starter** plan. **This differs from the recommendation (Growth).** The design copes with the higher volume through a per-connection monthly read limit and workload ceiling (§2.3), staggered jobs and a concurrency cap on the `costmap` queue (§10), and the exact CloudWatch figure in the opt-in dialog plus the month's actual figure on "How it runs". Because S5b needs the application map, the map itself must be in Starter too; PRD v2 §7 lists "application cost map" under Growth and ADR-023 Q4 notes the same, so the PRD needs a separate amendment (A2b).

## Amendments (proposed, 20 Dec 2026)

**Status: PROPOSED.** These come from the S5b implementation plan (written 17 Dec 2026, revised after independent review 20 Dec 2026; kept with the research files in `cloudoptics-reports/costmap-s5b-sdd/`). That plan builds the whole of this ADR in 41 tasks and 17 PRs. Nothing below changes the sections above until the founder accepts it. On acceptance, the plan's records task (Task 40, the last PR) folds each one into the section it names, adds the founder's answers with dates, and fills in the DC and T results.

**State on 31 Dec 2026** (checked against main). X3 is **ACCEPTED** (20 Dec 2026, FQ9 = a); every other amendment is still **PROPOSED**. The founder's answers to the plan's questions are recorded as decided in the table under "Founder questions raised by the plan": FQ5, FQ6, FQ8 and FQ9 on 20 Dec 2026, and FQ1–FQ4, FQ10 and FQ11 on 24 Dec 2026, each (a). Formal acceptance of amendments X1–X15 as a whole (the plan's records task) is not recorded, so they keep their PROPOSED labels. Many are already built. X1, X2, X4, X8, X12, X16 and X20 are marked **BUILT** below with the code that does what they say; the others were not re-checked for this note, so no BUILT mark does not mean not built. Where a built amendment differs from the section it amends, the code follows the amendment, and that section carries an *As built* note. Built is not accepted: the founder can still change or reverse what was built for a proposed amendment, and Task 40 still folds each one in only on acceptance.

Each amendment carries one of three labels:

- **PROPOSED — correction.** The ADR text is stale or contradicts itself, and the plan raises no founder question. It takes effect when the founder accepts the amendment set.
- **PROPOSED — follows a founder decision.** The amendment records a decision already taken.
- **PROPOSED — pending founder approval.** The plan asks the founder (owner action O4: "approves X9–X15", and the founder questions FQ1–FQ11 named on each item).

### Pilot scope and timing

- **Scope (founder, 17 Dec 2026).** All ten stages S5b.1 to S5b.10, live for any client in the 8-week client pilot that starts in January 2027 (PRD v2 stage 3d, feature ARC). The coordinator's earlier pilot-slice decisions are withdrawn. This replaces the opening line "It runs after ADR-023's S5; its output is consumed by S6": S5b is built before ADR-023 S5 and S6, and builds the parts of them it needs (X4).
- **Two paths per recommendation (founder, 17 Dec 2026).** Advisory: the client's team builds it from our plan and analysis. Implementation: "Ask Cloudboosta to build this", a separate paid project done by Cloudboosta's cloud architect and DevOps engineer with access the client grants for that project. Cloudoptics stays read-only (MAP AC8, §10 "records only").
- **Schedule (plan, rebased 20 Dec 2026).** Build day 1 is Mon 21 Dec 2026, with three implementer lanes. The critical path (PR 4 → PR 3 → PR 5 → PR 6 → PR 8 → PR 9 → PR 10b) ends **Tue 19 Jan 2027**. Every PR has merged by **Thu 21 Jan 2027**, and three working days of buffer run to **Tue 26 Jan 2027**. Migrations 0060 to 0068 are numbered in planned merge order.
- **What clients see when**, if pilot week 1 starts Mon 11 Jan 2027 (founder question FQ4; the alternative is to start week 1 on Mon 25 Jan 2027 with everything on day 1):

  | From | Customer-visible |
  |---|---|
  | Before week 1 | Template 2.3.0, the opt-in dialog with the CloudWatch charge (Q14), first profiles (tier H reads up to 365 days at once) |
  | Mon 11 Jan (week 1) | "How it runs"; team day rate |
  | Tue 12 Jan | Q-A5 and Q-A6 |
  | Mon 18 Jan (week 2) | "Tune what you have" with ranges; the report page; "What we couldn't see" (§11); "Ask Cloudboosta to build this" |
  | Tue 19 Jan | "Other ways to run it", re-platform recommendations behind the review gate |
  | Wed 20 Jan | Drift starts counting; the first "crossed" state is possible 7 days later (week 3) |
  | Weeks 2–3 | Judge (a2) reads T25 (load 4–11 Jan, bills about 13 Jan plus the CUR lag); judges (b) and (c) first monthly run |
  | Weeks 3–8 | Weekly tier F and drift; C1 effort reports; judge (a) counts grow |

- **What §8's pass means in the pilot.** Pass for S5b stays (a), (a2) and (d). With 3 to 5 pilot clients, (a) will most likely still read "not yet passed" at week 8 (it needs 20 judged applications). So S5b runs the whole pilot unpassed on (a), behind the review gate below, and the PRD 3d exit gate says so.

### Pilot review gate (X5) and report wording (X2)

The two pilot safety nets, summarised here and detailed in X2, X5, X6 and X13:

- **Review gate.** Every re-platform recommendation (M24–M29, M31, M32, M35, M36 with status `recommended`) is shown to customers only after Cloudboosta's technical lead approves it on a staff screen. Until then the customer sees "Being checked by Cloudboosta" with no number, plan, chart or wording, and after approval "Reviewed by Cloudboosta". Flag `costmap_deploy_review`, default on. Staff reads are written to the tenant's audit log.
- **Report wording by Claude (ADR-023 Q7 = A, 17 Dec 2026).** Claude writes only the summary and the "why" paragraphs, from the frozen customer evidence pack, through the official `anthropic` Python SDK in one module (`costmap/report/narrative.py`). Names are replaced by generic labels by default. The validator and the template fallback work as in ADR-023 §10.4 with A9. The model that served is stored per report.

### X1. Template 2.3.0, not 2.2.0 — PROPOSED — correction — BUILT

The cost map S3 split-data opt-in shipped template 2.2.0 (ADR-023 "Stage 3 amendments"; `test_version_is_2_2_0`) before S5b started. Every "2.2.0" in this ADR (§1, §7, §10 jobs, §11, §12, T11, A2) therefore becomes **2.3.0**, which includes 2.2.0, and `resource-role.yaml` becomes **1.2.0**. §1.3's sentence "The map role is defined on the S1 branch and is not in this branch's template" is also stale: `MapRole` is in `cloudoptics-access.yaml` and, conditionally, in `resource-role.yaml`, so the CI wildcard check runs against the real map role.

*Built (checked against main 31 Dec 2026):* `SCALING_TEMPLATE_VERSION = "2.3.0"` (`apps/api/src/cloudoptics/connectors/aws.py:49`); the map role's `ScalingConfiguration` statement in the published 2.3.0 template (`infra/cloudformation/published/cloudoptics-access.yaml:984`); `resource-role.yaml` at 1.2.0 (`infra/cloudformation/resource-role.yaml:9`). §1 and §11 carry *As built* notes; the body still says 2.2.0 until Task 40 folds this in.

### X2. Report wording with names redacted by default — PROPOSED — follows a founder decision (Q7 = A, 17 Dec 2026) — BUILT

ADR-023 §10.4 turned "Redact names sent to AI" on by default only for workspaces with a sensitive answer. Q7 = A came with the condition that names are hidden by default. So the setting becomes `narrative_real_names`, **off by default for every workspace**: the pack carries generic labels ("web service", "worker 2", "database 1", "load balancer") instead of names, ARNs, ids, tags or account ids. Labels are mapped back to real names only after validation, and only when an admin turns real names on. Otherwise the customer sees the labels next to a legend that links each label to its resource, and we render that legend, not the model. A second setting, `narrative_enabled` (default on), turns the wording off entirely and gives template text (ADR-023 §10.4). A9 applies in full. Any `stop_reason` other than `end_turn` (including a refusal or running out of tokens), an API error or the 60-second time-box gives template text. Re-rendering never calls the model. The pilot uses `claude-opus-5-5`, one setting (`CLOUDOPTICS_NARRATIVE_MODEL`). The choice of model (FQ2) and whether to enable the server-side refusal fallback (FQ10) are **pending founder approval**. Before the first pilot report with wording, Anthropic goes on the sub-processor list and into the privacy notice (owner action O11). Until then every report uses template text through the same, tested code path.

*Built (checked against main 31 Dec 2026):* `costmap/report/narrative.py` (`write_narrative`, :245; any `stop_reason` other than `end_turn` gives template text, :307), `labels.py` (`make_labels`, :83), `pack.py` and `validate.py`; `tenant.narrative_real_names`, default false (migration 0071). Two differences from the text above: **`narrative_enabled` is off by default**, both the platform switch (`CLOUDOPTICS_NARRATIVE_ENABLED`, `platform/settings.py:319`) and the workspace setting (0071 added it with default true; 0072 set the default and every row to false); and the request asks for the server-side refusal fallback (`fallbacks="default"`, `narrative.py:292`) and stores the model that served (`response.model`, `narrative.py:304` and `:333`; the report's `model`, `deploy_jobs.py:2044`), as FQ10 = (a), decided 24 Dec 2026, asks. Nothing is sent while the platform switch is off. FQ2 = (a) was decided the same day, so the text above saying both are pending founder approval is out of date. The model is the setting `narrative_model` (`settings.py:320`, `claude-opus-5-5`), and the time-box is 60 seconds (`narrative_timeout_s`, `:322`). ADR-023 "Decisions for S5b" says the same.

### X3. Price List calls from our identity need one IAM change — ACCEPTED 20 Dec 2026 (FQ9 = a)

§3.2 and ADR-023 §10.1 say the Price List is read "from **our** account". The worker's only AWS identity of our own is the IAM Roles Anywhere broker role, which allows `sts:AssumeRole` only. The plan adds `pricing:GetProducts`, `pricing:DescribeServices`, `pricing:GetAttributeValues` and `ec2:DescribeSpotPriceHistory` to the broker, applied by a Staging setup run (owner action O2). No customer role gains anything for pricing. The customer billing role's existing `pricing:GetProducts` is not used, because ADR-023 §2 says the customer's role needs no pricing permission. FQ9 asks whether to keep that (recommended) or use the customer's billing role.

*As built (checked against main 31 Dec 2026):* the broker role gains two actions, `pricing:GetProducts` and `ec2:DescribeSpotPriceHistory` (`PRICE_LIST_READS`, `infra/aws/bootstrap.py:229`); `DescribeServices` and `GetAttributeValues` are left out because nothing calls them (ADR-023 §10.1 says the same).

### X4. ADR-023 S5 and S6 prerequisites built here, minimally — PROPOSED — correction — BUILT

S5b needs pieces that ADR-023 places in S5 and S6, and those stages are not built yet. S5b builds them in their smallest form:

- the move-catalogue schema, loader and `wa_ids.yaml` (ADR-023 §6, §10.2), **without** the M1–M12 entries, which stay in ADR-023 S5;
- the planner (§10.3), with ADR-023's conflict order as a fixed list that stays empty until S5;
- `map_report` (ADR-023 §8, §10.5) with the A4 columns;
- the report page with ADR-023 §10.6 sections 1 (summary), 4a–4c, 5 (couldn't see) and 6 (appendix), with a print layout.

The current and optimised **diagrams** in the report (ADR-023 §10.6 items 2 and 3) stay in S6. With them goes §10's "A recommended re-platform move is drawn in the optimised diagram as a graph transform". Until S6, the report links to the S4 diagram page instead.

*Built (checked against main 31 Dec 2026):* the move catalogue in `costmap/moves/` (`schema.py`, `catalogue.py`, `wa_ids.yaml`); the planner's conflict order, `CONFLICT_ORDER` in `costmap/deploy/plan.py:111`; `map_report` (migration 0066); the evidence pack, checker and wording in `costmap/report/`; and the report page with its print layout (`apps/web/src/pages/applications/Report.tsx`, `report.print.css`). Two differences: the conflict order is the full ADR-023 §10.3 list (#184), never the empty list planned; and the S5 work has since built M1–M8 and M10–M12 with their move cards, behind the `costmap_moves` setting, which is off (`platform/settings.py:299`; ADR-023 "Amendments for S5 moves").

### X5. Pilot review gate — PROPOSED — pending founder approval (FQ1)

*Decided 24 Dec 2026: FQ1 = (a), re-platform recommendations only, on until judges (a) and (a2) both pass; M17 is not gated. FQ11 = (a). Built in plan Task 27 (see "Review routes" under Reviews and build requests).*

Judge (a) needs at least 20 judged applications, so with 3 to 5 pilot clients it will read "not yet passed". To make up for that, every re-platform recommendation is shown to customers only after a staff approval. The approval is tied to the recommendation's `decision_key` (X13). The flag `costmap_deploy_review` is on by default. A pending recommendation's numbers, plan, chart and wording are null in every customer route, its break-even and detail routes answer 404, and the customer evidence pack carries only its status, so the summary cannot mention its saving. The staff review screen (platform admin with MFA) shows the workspace and application names, workloads and numbers. Every staff read and decision is written to the tenant's audit log, as support access is, and pilot agreements must say that Cloudboosta staff see these (owner action O8). Tune moves M13–M23 are not gated. FQ1 offers (a) re-platform only, on until judges (a) and (a2) both pass (recommended), (b) also the Spot move M17, or (c) no gate. If the answer is (c), the flag defaults to off and nothing else changes.

### X6. Implementation requests — PROPOSED — pending founder approval (FQ3)

"Ask Cloudboosta to build this" adds a table `map_build_request`, a member and admin route, a staff list, and, when the setting is on, an email to staff through the existing mailer. The email's subject is "New build request". Its body holds only the request id and a staff link: no workspace, application or resource name and no amount (tests assert this). A request records interest and changes nothing in AWS. If a later report withdraws the recommendation or changes its `decision_key`, the request stays and is marked "changed", and the customer reads "This recommendation changed after you asked. Cloudboosta will contact you". FQ3 asks whether staff also get the email (recommended) or use only the staff page.

### X7. Weekly price-check failure emails staff — PROPOSED — correction

§3.6 says a failed weekly `catalogue.verify_prices` "opens an issue labelled `catalogue`". The worker holds no GitHub credentials, and giving it some would widen what a compromised worker could do. Instead, a failure emails staff and shows a red row on the staff acceptance page. The option is still marked couldn't price until fixed.

### X8. Drift runs 20 minutes after the profile slot — PROPOSED — correction — BUILT

§7 gives the drift job the fixed time `53 4 * * *`. §10, written later for Q17, gives "20 minutes after that connection's profile slot", with profile slots spread across 04:00–08:00 UTC. The later decision wins: drift runs at each connection's profile slot plus 20 minutes. Otherwise drift would read data that the day's profile had not yet written.

*Built (checked against main 31 Dec 2026):* `DRIFT_AFTER_SLOT`, `drift_at` and the profile tick that queues both jobs (`costmap/jobs.py:51`, `:285`, `:318`). The tick runs every 10 minutes from 04:00 to 07:59 UTC, so slots run 04:00 to 07:59 and the drift checks 04:20 to 08:19. No template version is checked (§7, *As built*).

### X9. Commitment-covered cost on bill rows — PROPOSED — pending founder approval (O4)

§4.6's utilisation check needs "the bill's Savings Plan effective cost on each line", which `cost_resource_daily` does not keep. Migration 0060 adds `commitment_effective_usd` beside A1's `list_cost_usd`: the sum of `EffectiveCost` over the FOCUS rows in the same group key that carry a `CommitmentDiscountId`. The grouping key does not change, so no row count changes. Both columns are forward-only (A1b). Pilot workspaces reload their December 2026 bills through the existing reload path (owner action O12), so the price check and the ±5% gate read "judged" rather than "not judged".

### X10. Seeds in two streams — PROPOSED — pending founder approval (O4)

§4.5 and §4.7 ask for common random numbers across all options of a workload, and also for a seed per (workload, option). Taken literally, the two cannot both hold. The plan resolves this with two streams. Shared draws, seeded by the workload alone, cover the traffic month, `b` and ε, and every option of the workload uses them. Option draws, seeded by `(workload, option)` with the §4.7 `SeedSequence`, cover only the unknowns specific to that option (Lambda memory, cache-hit share, LMI concurrency, effort, dual run). So the comparison between options is not noise, and each option stays reproducible on its own.

### X11. The day rate on the existing workspace route — PROPOSED — pending founder approval (O4)

§10 lists `PATCH /v1/tenants/{t}/settings` (`engineer_day_cost`). The workspace already has an admin-only, audited `PATCH /v1/tenants/{t}`, so the day rate goes there as `engineerDayCost` and `engineerDayCurrency`, stored on `tenant` (migration 0065), and clearing sends `null` for both. This avoids a second route that would update the same row. Q11 (no default rate) is unchanged.

### X12. New global price tables — PROPOSED — pending founder approval (O4) — BUILT

§3.2 and ADR-023 §10.1 say prices are cached in "the existing `price_catalog`". Its rows are static items loaded by migration and carry no Price List version, so it cannot hold `version`, `publicationDate` and `effectiveDate` per rate. Migration 0062 adds two global reference tables, `aws_price_rate` and `aws_spot_price`. They hold only public AWS prices, have no `tenant_id`, and are allow-listed in the RLS lint with that reason. A failed refresh keeps the last good rows with their date, and a report never prices with rates older than 35 days. **Accepted risk (proposed).** The API and the worker share one database role, so "only the worker writes the price tables" is enforced by code and a scan, not by the database. Mitigations: the tables hold public data only, every report records the Price List version it used, and the weekly check compares against the live Price List. Revisit before general availability.

*Built (checked against main 31 Dec 2026):* the tables are created by migration **0064** (`0064_aws_price_cache.py`), not 0062, with `aws_spot_fetch` and `catalogue_price_check` beside them, all listed with their reason in the RLS lint (`tests/test_rls_lint.py:41`). Rates older than 35 days are stale (`STALE_AFTER_DAYS`, `costmap/options/rates.py:58`). Migration 0088 added `aws_price_listed`, the refs fetched in full per Price List version, which `costmap/price_source.py` uses to keep one version per (service, Region) for every caller (PRICE-GROUP, #239).

### X13. Approvals keyed on the decision, not on `facts_hash` — PROPOSED — pending founder approval (O4, FQ11)

`facts_hash` (A8) covers daily tier D profiles and weekly prices, so it changes with almost every report. An approval keyed on it would expire every day. Instead, an approval is keyed on a `decision_key`: a SHA-256 over the workload, option, variant, move, status, the application's six answers, and the options, vetoes and moves catalogue versions. The approval reopens (old row `superseded`, new row `pending`) when that key changes, when the P50 monthly saving moves by more than 25% or $50 from the approved figure (whichever is larger), or when P10 changes sign. Daily profile and weekly price refreshes alone do not reopen it. The customer evidence pack and summary carry no numbers of a pending item. Approving a recommendation re-runs the report job, which costs one more model call. `facts_hash` still identifies each report's exact inputs for reproducibility. The 25% and $50 thresholds are design parameters in FQ11.

### X14. Medium-confidence cap until the round trip passes — PROPOSED — pending founder approval (O4, FQ11)

§8 says only that a failing (a2) pair caps that translation's moves at low. Until T25 has a result, nothing in §8 limits them. The plan adds a cap: until judge (a2) passes for a translation, its moves (ASG → Lambda M25, ASG → Fargate M24) are capped at **medium** confidence, so they can be recommended in pilot weeks 1–2 but never as "high". A failed pair still caps them at low, which is never a recommendation. The round trip runs in the staging account from 4 to 11 Jan 2027, within a budget the founder approves (FQ5, our estimate US$45–70, approval by Wed 23 Dec 2026).

### X15. Break-even on the P50 curves, with a time-box fallback — PROPOSED — pending founder approval (O4, FQ11)

The plan confirms §4.5: break-even is each sign change of P50(C_P) − P50(C_A) on the grid, bisected. It adds one bound. When a report would pass half its 120-second time-box, break-even is worked out only for the three options with the largest P50 saving (`BREAKEVEN_TOP_N = 3`, design parameter). The others show their comparison without a break-even point, and the report says so. This keeps a large application's report from timing out with no result.

### X16. Drift at the report boundary — PROPOSED — DECISIONS by the S5b controller (PR 11 fix rounds 1 to 4 and PR 11b rounds 5 and 6, 24 to 25 Dec 2026), the founder can override — BUILT

*Built:* `rank.Boundary` (`costmap/deploy/rank.py:157`), `drift.step` and `drift.boundary` (`costmap/deploy/drift.py:186`, `:303`), the job in `costmap/drift_jobs.py`, migrations 0073 and 0082.

PR 11's first state machine matched §7, but the report re-ranked every day on that day's numbers: a recommendation whose P10 fell to zero became `costs_more` the same day, so it was never "shown" for 14 days and never withdrawn, and a new option was recommended the day its numbers allowed, with no hysteresis. ARC-AC6's "without flapping" must hold for what the client sees, so:

1. **DECISION 1: the report boundary** (re-platform options only; tune moves are unchanged; `rank.Boundary`). (a) The option recommended in the latest ready report whose gate passed (a report whose gate failed recommends nothing, so it carries nothing; else one the drift state still has as shown) stays recommended until the drift check withdraws it or a crossed rival replaces it (d), while it is a candidate in every way but the day's numbers (listed, gate passed, confidence medium or better). Its numbers update; on a day its rank would have demoted it (`costs_more`, `payback_too_long`, `lower_ranked`) it carries a plain note, `traffic_rechecking`: "Traffic has changed; we're re-checking this recommendation." An option today's rank would have recommended instead is listed with `keeps_current`. (b) An option not recommended before is recommended only when today's rank recommends it and either this is the workload's first ready report (no earlier ready report advised on it with the gate passed, and no drift row) or its drift state is `crossed`; otherwise it is listed with `saving_not_steady` and followed daily. (c) A withdrawal goes through 25b's rules (approvals kept, build requests marked changed). (d) *Fix rounds 2 to 4 (S9):* an incumbent no longer rides out `lower_ranked` for ever. When the option today's rank recommends instead is `crossed` (seven passing days in a row: the hysteresis) and the incumbent's own state is not, the rival replaces the incumbent, which keeps today's reason. When both are `crossed`, the rival replaces the incumbent only when two tests hold on the drift rows' margins (`margins`, migration 0082; `rank._overtakes`). **The week** (round 5): its mean margin over its last 7 readings (`rank.SWAP_WINDOW`) beats the incumbent's by at least ENTER (0.10; `rank.SWAP_GAP`). **The long window** (round 6; PROPOSED, the founder can override L and the band): its mean over the last span = min(n, 28) readings (`rank.LONG_WINDOW`; n is the number of the **incumbent's** readings, an expanding mean, so with 7 it is the week's mean and the week's test alone decides, as in round 5) beats the incumbent's over the same most recent readings by at least 0.05 (`rank.LONG_BAND`, half the gap). A rival with fewer readings than the span waits (round 6 verify, below). Both means are over the same most recent readings of the two options, so they are compared exactly as sums, with no division or rounding: the rival's 7 margins minus the incumbent's ≥ 0.70, and over the span ≥ span × 0.05 (1.40 over 28). Which of the two crossed first plays no part. Both margins are measured against the same T-present, so a gap is real extra saving. Swapping back then needs the week's gap to swing by 0.20 and the long gap by 0.10 (from +0.05 to −0.05), or the new incumbent to leave `crossed` (14 days at m ≤ +0.03) while the old one is still crossed; two crossed options whose rank alternates don't swap every day. The incumbent stays while it has fewer than 7 readings (since its window was last emptied, or a row written before 0082), while the rival has fewer readings than the span, and when either window is frozen (fix round 6, below). *PR 11b (3d-37b), round 5: a week of readings.* Round 4 compared the two last margins, so a gap that swings by 0.20 or more within a week still flipped the recommendation: B 0.15 ahead on weekdays and A 0.10 ahead at weekends flipped it 16 times in 63 days, and a pure ±0.20 swing did too (`test_a_weekly_cycle_swaps_the_recommendation_at_most_once`, run on af033d4). *Rule chosen:* the mean over the last 7 daily readings. Any cycle that repeats every 7 readings has the same sum over every 7 consecutive readings, so its mean doesn't move: a weekly cycle swaps at most once, on its mean gap (B 0.30 ahead on weekdays and A 0.10 at weekends: once; the two cases above: never), and never back. *Rejected:* swapping only after the gap has held at 0.10 or more for 7 days in a row. It stops a weekly cycle too, but it would never let in a rival that is far ahead on average and dips under the gap one day a week (B 0.50 ahead on weekdays and 0.05 at weekends saves more every day, and would never replace A), while the bill follows the mean; and its counter belongs to a pair whose incumbent is the report's, not the drift check's, so the drift state would have to copy the report's incumbent rule and reset on each change. The window is per item, one column. Round 5's price was up to 6 days more than round 4 on the smallest sustained lead (7 readings instead of 1). *Round 6: the long window (review of #214).* The week's mean averages out a weekly cycle but not a longer one: any cycle whose 7-reading mean gap moves by 0.20 or more flipped the recommendation twice a cycle. Over 120 days with both options crossed (`test_a_cycle_longer_than_a_week_swaps_the_recommendation_at_most_once`, run on 55193399, the round-5 code): fortnightly, 7 days each way at ±0.14, 16 flips (15 in the reviewer's run); 4-weekly, 14 days each way at ±0.10, 8; a month-end week (A 0.20 ahead in the last 7 days of each month, B 0.12 ahead the rest), 7, twice a month. A long mean that need only be no lower (a band of 0) fixed the month-end case in the reviewer's run but left the fortnightly one at 11 flips: a symmetric cycle has a long mean gap of about 0, so the band must be positive. *Rule chosen:* the veto above, L = 28 readings, band 0.05. With it each of those cycles gives 0 swaps in 120 days, with every day read and with every third day, every Saturday or every Monday unread (4-weekly at ±0.14 with every third day unread: 1 swap, never back); the weekly cases are unchanged (0, 0, 0, and the one swap on day 7). *Why 28 and not 31 or 32.* All three pass every pattern above. A sweep of 128 more cycles (square waves of 14 to 56 days at ±0.10 to ±0.30, and batches of 3 to 10 days at the start or end of each month, A 0.20 to 0.40 ahead and B 0.10 to 0.15 the rest; 120 days each, with every day read and with Saturdays unread) separates them. 28 is four whole weeks, so a cycle of 7, 14 or 28 readings has the same sum over every 28 consecutive readings and can't swap back at any amplitude once the window is full; with 31 or 32, a 4-weekly cycle at ±0.20 or ±0.30 with Saturdays unread flipped 5 to 8 times (28: 0 or 1). No month-start or month-end batch flipped twice with any of the three. 31 and 32 do better on a 6-week cycle at ±0.14 (28: 4 or 5 flips, 31 and 32: none). 28 also lets a real change through 2 to 4 readings sooner. Compute Optimizer offers a 32-day lookback because "If you have monthly cycles, the 32-day lookback period can capture monthly workload patterns"; 28 readings miss 0 to 3 days of a calendar month, and the sweep found no monthly batch that needs them. *The bound, plainly.* A rival that leads by at least 0.10 on every reading (and is today's choice) replaces the incumbent within 28 such readings, four weeks of daily readings, however long or large the incumbent's lead was: after 28 the window holds the rival's lead alone. After j readings of lead P that follow an incumbent's lead G over the whole window, it swaps once j ≥ max(7, 28 × (G + 0.05) / (G + P)): from level (G = 0), 14 readings, two weeks; after the incumbent led by the gap (0.10), 21, three weeks; after 0.20 (the reviewer's reversal: A 0.20 ahead for 60 days, then B 0.10 ahead), 24; after 0.70, 27. Round 5 swapped after 7 readings at the smallest lead (6 days more than round 4's 1); round 6 adds 7 to 21 days to that: 14 in the bound test's case (21 readings against 7) and 21 in the worst case (28 against 7). A larger lead swaps sooner: 0.70 ahead after a 0.10 lead, 5 readings (`test_a_sustained_lead_swaps_after_at_most_four_weeks_of_readings`, `test_a_reversal_after_a_long_lead_swaps_within_the_long_window`). *The residual it removes:* cycles of 7 to 28 readings (weekly, fortnightly, 4-weekly) and month-end batches. *The residual left, for the founder:* a cycle whose 28-reading mean gap still swings by more than 0.10 flips, about twice a cycle. Over 150 days (the reviewer's runs, confirmed here): a 20-day square cycle (10 days each way) at ±0.20 or ±0.30, 12 flips (120 days: 9); a 21-day one at ±0.30, 11 (at ±0.20, 1); 6-weekly at ±0.14, 6 (120 days: 4); 8-weekly (4 weeks each way) at ±0.10, 4 (120 days: 3; round 5: 4). A 20- or 21-day period doesn't divide 28, so 28 readings hold one and a half or one and a third cycles and the mean moves with the phase; 6- and 8-week cycles are longer than the window. While the window fills (the first 28 readings after a crossing or a restart) it is shorter, so a fortnightly cycle at ±0.30 can still flip twice then (days 11 and 18), and never after. A longer window catches longer cycles at the price of a longer bound (L readings); that is the founder's trade. *The frozen window (fix round 6).* The boundary used a crossed row's window however old it was: an item that left the drift check's list (out of the top three, still listed) kept its crossed state and a window from weeks before, and on the day today's rank chose it again it could replace the incumbent on those readings. The report now reads `updated_at` (`deploy_jobs.BOUNDARY_ROWS`) and ignores a window whose last step is more than 2 days (`drift.MAX_GAP_DAYS`) before the report's UTC day (`drift.boundary`): the item stays crossed, the incumbent stays, and the item's next step restarts its run (its window goes on, round 6 verify) and makes the window current again; as a rival it then waits until it has as many readings as the incumbent's span (`test_a_crossed_option_that_left_the_top_three_cant_win_on_its_frozen_window`, `test_the_job_keeps_each_items_margin_window`). A crossing needs 7 readings in a row, so a newly crossed item has its week. Readings, not calendar days, fill the window, as they fill the runs. *Round 6 verify: two short-window holes.* (1) *A short outage reopened the fill period.* A run restart (more than 2 days without a step) emptied every window, so after each outage the long window was a week again and a longer cycle flipped the recommendation while it refilled: a 4-weekly cycle at ±0.20 with a 2-day outage every 40 days flipped 3 times in 150 days (0 without the outages), with a 3-day outage 3, at ±0.10 2 (`test_a_short_outage_doesnt_reopen_the_fill_period`, run on 66ea8c7). Now a restart resets only the run counters; across a gap the workload shared (an outage: none of its other drift rows was stepped after the item's last step) the window goes on, and only more than 28 days without a step (`drift.WINDOW_GAP_DAYS`, a whole window of daily readings: the newest reading is then older than the weeks it would be compared over) or the N5 reset of an item no longer advised empty it; a gap only the item had empties it too (round 6 verify 2, below). The two rules agree with the frozen-window cut-off: while an item isn't stepped (an outage, out of the top three, unpriceable) its window is frozen and the report ignores it, so the incumbent stays; once the item is read again its window, the readings before the gap and the new one, is used. Those outage cases now give 0 flips, and nothing else changed (every pattern above, the bound and the reversal cases give the same counts and days). How short: a cycle that repeats within 28 days has the same sum over any 28 days in a row; when u days without a reading fall inside the span of the last 28 readings, those readings cover 28 + u days, which shifts their sum by at most u times the cycle's swing (2a for a gap of ±a). Under the band's 1.40 (28 × 0.05) no swap can follow, so **fewer than 0.70 / a unread days within the last 28 readings cannot cause a swap**. For a single outage that is one shorter than 0.70 / a days: up to 6 days at ±0.10, 4 at ±0.14, 3 at ±0.20, 2 at ±0.30 (pinned in that test; with such an outage every 40 days the round-6 code flipped 3 times in 150 days on each; the verifier found no extra swap just under it in 14 phases × 14 start days). The bound is on the total, not per outage: repeated outages add up inside the span (`test_unread_days_within_the_window_add_up`). Over 150 days of a 4-weekly cycle (`probe/r8.py repeat`), 2 days every 10 at ±0.30 swapped twice here (days 48 and 93) and 3 days every 10 at ±0.20 twice (days 50 and 96), where the cycle alone never swaps (the verifier's runs, at other phases: 3 swaps each, on days 57, 73 and 143 for the first); every pattern under the total bound gave 0 (1 day every 10 at ±0.10, ±0.14 and ±0.20; 1 every 7, 2 every 14 and Saturdays at ±0.10). Weekends unread gave 0 at every amplitude from ±0.10 to ±0.30, though up to 12 days of the span are unread: the bound is a worst case. *Residual, for the founder:* a longer outage can still swap the recommendation, usually once and not back (from 4 days at ±0.20, 3 at ±0.30); a 14-day outage at ±0.20 or ±0.30 can swap and swap back, and an outage at or over the limit every 40 days can swap each time (±0.30, 3 days every 40: 3 flips in 150 days, as before). Over 192 outage cases (8 cycles; single outages of 2 to 29 days at two phases, and repeated ones; 150 days) the flips fall from 178 to 102: outages of 2 or 3 days from 55 to 10 (6 of them the fill-period swap a week-on cycle makes without any outage, 4 at ±0.30 with 3 days), 4 to 7 days from 73 to 45, 10 to 14 days from 30 to 27, 28 or 29 days unchanged at 19; 6 cases are one flip worse (outages of 5 to 14 days in 4-weekly cycles at ±0.14 or ±0.20). More than 28 days without a step empties the window and the fill period comes back, once. (2) *A restarted rival was judged on a short span.* The span was the shorter of the two windows, so a rival back from a restart with a week of readings 0.10 ahead was compared with the incumbent over that week alone, though the incumbent's 28 readings had it 0.20 ahead on 21; it replaced the incumbent, and could swap straight back while the new incumbent's window filled. In a 4-weekly cycle at ±0.20 (a week on), the rival out of the top three for 4 days, unreadable for 3 days, or back after an N5 reset gave 2 flips in 120 days instead of 1 (`test_a_restarted_rival_waits_for_a_full_comparison`, run on 66ea8c7). Now the span is the incumbent's (min(its readings, 28)) and the rival waits, fail closed, until it has as many readings; both are compared over as many of their most recent readings, which are the same days only when neither option missed a day the other had: a gap only one option had now empties that option's window (round 6 verify 2, below), so the same span is the same days, but for a single day one alone missed. Those cases give 1 flip (the fill-period swap on day 20), never back. A rival whose window was emptied counts its readings from then, so the 28-reading bound still holds for a lead that starts after its restart. An incumbent reset by N5 is no longer advised, so it is no incumbent; a crossed rival replaces it once (by design, not a flap). *Round 6 verify 2: a gap only one option had (review of a7c39aa).* Keeping a window across any gap of up to 28 days failed open when the gap was the item's alone: out of the top three, or unpriceable, while the incumbent was read, its window held readings weeks older than the incumbent's, and once it was stepped again the boundary compared the two over different days. B 0.70 ahead on days 1-35 but ranked second, out of the top three on days 36-55, then ranked first from day 56 at A's margin, with no lead, replaced A on day 57 on a7c39aa (on 27 readings three to seven weeks old and one new one; after 28 readings before it left, on day 50; round 6 made no swap). Now `drift.step` keeps the window across a restart only when none of the workload's other drift rows was stepped after the item's last step (`others`: the rows' last step days, which the job reads once before the day's steps); otherwise the window starts again with the day's margin, and as a rival the item waits until it has the incumbent's span (fail closed). The probe no longer swaps (`test_a_crossed_option_that_left_the_top_three_cant_win_on_its_frozen_window`, B leaving after 10, 28 and 35 readings, run on 1ccb62e; `test_a_restart_keeps_the_window_only_across_a_gap_the_workload_shared`; through the job, `test_the_job_keeps_a_window_only_across_a_gap_the_workload_shared`, which also checks that another workload's rows don't count). Shared outages are unchanged: the 192 outage cases above give the same 102 flips, case by case. The 84-case restart sweep (four cycles; outages, 4 days out of the top three, 3 days unreadable, N5 resets, at four starting days, and the four cycles alone; 120 days) goes from 34 flips to 38, the cases of 2 or more flips unchanged at 3 (A's N5 reset, replaced by design): the 4 new flips are an incumbent unreadable for 3 days while its rival was read; its window now starts again, so the pair is compared over its new readings while they refill, and the rival replaces it once, never back. The long gap stays 28 days (the verifier swept 2, 4, 5 and 28: 28 gives the fewest flips, 102 against 125 to 178). Residual: a gap of at most 2 days (a single day without a reading) doesn't restart the run, so an item that alone misses one day keeps its window, one day behind the others'; the week's test still needs the rival's last 7 readings to lead by 0.10. *Precedents (read 24 Dec 2026):* Compute Optimizer advises "a lookback period that captures critical signals from your workload utilization history" and offers "14 days (default), 32 days, or 93 days"; "If you have monthly cycles, the 32-day lookback period can capture monthly workload patterns": the window spans the cycle it must see. Cost Anomaly Detection evaluates spend "using machine learning methods to minimize false positive alerts. For example, you can evaluate weekly or monthly seasonality and natural growth": weekly and monthly cycles are expected in AWS spend and are not a change. The SRE workbook's "Increased Alert Window" names the trade: "Better precision ... by ensuring that the error rate is sustained for longer", against a longer reset time. *Fix round 4:* round 3 also let a rival that crossed later than the incumbent replace it when its margin was no lower. That brought the flap back: once a rival that crossed earlier wins on the gap, the old incumbent is the one with the later crossing, and it returned as soon as its margin was no lower, so a swing of about 0.10 was enough. A weekly traffic cycle (B preferred and 0.15 ahead on weekdays, A preferred and 0.02 ahead at weekends, as Lambda against Fargate can be) flipped the recommendation twice a week, 13 to 15 times in 60 days. That rule is gone (`test_a_weekly_cycle_between_two_crossed_options_never_flaps`), and with it the crossing day the boundary carried for it (`Boundary.crossed_on`). Examples (`tests/test_deploy_drift_boundary.py`): A saves 120 at m 0.12 and B 600 at m 0.6, B preferred from day 2, both crossing on day 7: B is recommended from the report day 7's crossing queues and stays; B crossing on day 7, A on day 12, B preferred from day 13: B is recommended from day 13; a later crossing with a lower margin, or one only 0.02 ahead, never takes over; a gap of 0.07 never swaps. The status-driven M31 keeps today's rank (AWS's reason, not traffic): it needs no crossing and is never withdrawn, though an incumbent still holds against it. A failed gate still recommends nothing (S43); the incumbent returns the next passing day. `decision_key` leaves the reason out, so ids, keys and approvals are unchanged; a held option whose P10 changes sign is still reopened for review (ARC-AC7) while its status stays recommended.
2. **DECISION 2: one basis.** The margin is measured against the report's basis, the T-present with every kept tune move (§4.4 amended); `map_move_done` is no longer read by the drift check. On unchanged data the readings are the report's own numbers with no setup.
3. **DECISION 3: shown** is "recommended in a ready report since the last crossing", sticky, no longer "approved with review on": the report holds an incumbent whether or not it is approved, so its days at or below zero must count.
4. **Corrections.** *Fix round 3:* the drift route and the digest decide what is hidden by the customer read routes' own rule (`deploy_views.is_hidden` with the review setting, #192), so a rejected option, dropped from the pack, and an option hidden at read time after review is switched off and on again show no margin and no digest line; the boundary carries each crossed item's last margin (`Boundary.crossed_margin`; PR 11b: its last 7, then 28 in round 6, `Boundary.crossed_margins`). *Fix round 2:* the previous report is the latest ready one whose gate passed (S8); an item no longer advised loses `shown` and its run, so it has to cross again (N5); the run's log counts unreadable workloads with their exception types only (N6). *Fix round 1:* A gate other than `pass` gives no reading and destroys no state; rows go only when their item is really gone (25b's rule); a run restarts after more than 2 days without a step; "fresh" is new tier-D data (`window_h`'s end, stored as `data_end`), not the profile's `computed_at`; times are read in UTC; the route and the digest take visibility from the report's customer pack (round 3 replaces this with the read routes' rule); the digest amount never passes through a float; the digest sends no line unless it can name a number or a review is pending.
5. **Open question for the founder (N7).** When a held recommendation's P10 saving is at or below zero while its margin stays above zero, it is not withdrawn (withdrawal counts days at m ≤ 0), so the note "Traffic has changed; we're re-checking this recommendation." can stay indefinitely. Should the note change after, say, 14 days?

### X20. An adjustable AWS quota is a caveat, never a hard veto — PROPOSED — DECISION by the S5b controller (#174 review I1 and round 2, 22 Dec 2026), the founder can override — BUILT

*Recorded here 31 Dec 2026.* §6.1, §6.3 and the Sources have cited X20 and X20a since #174 (22 Dec 2026), but the amendment was written only in the S5b plan's list. The number is the plan's. The plan's X16 to X19 are other items: its X16 is the round trip's compute-only comparison (§8 (a2), *As built*), and X17 to X19 are not recorded in this ADR yet. This ADR's X16 above (drift at the report boundary) is a different item.

**X20.** A veto marked `adjustable` is an AWS quota the customer can ask AWS to raise. When its rule is true, the option is not blocked: it is a caveat (confidence at most medium) whose "before you move" line says to ask AWS for the increase. Two vetoes are adjustable (§6.3):

- V-LAMBDA-CONCURRENCY: Lambda's default of 1,000 concurrent executions per Region "Can be increased up to" "Tens of thousands", and "New AWS accounts have reduced concurrency and memory quotas" (Lambda quotas page, read 31 Dec 2026);
- V-APIGW-REST-TIMEOUT: the 29-second integration timeout of Regional and private REST APIs can be raised, "but this might require a reduction in your Region-level throttle quota for your account"; for edge-optimized REST APIs it can't (API Gateway REST quotas page, read 31 Dec 2026).

HTTP APIs over 30 seconds and edge-optimized REST APIs over 29 seconds stay hard blocks (V-APIGW-TIMEOUT). Reading the account's own Lambda quota (`lambda:GetAccountSettings`) is a follow-up.

**X20a** (#174 review round 2). All adjustable-quota caveats together count as one caveat in the §6.1 confidence rule: quota caveats alone cap confidence at medium and never compound to low, and a quota caveat plus any other caveat gives low.

*Built:* `adjustable: true` on the two vetoes (`costmap/options/vetoes.yaml:38`, `:80`); the schema requires an adjustable veto to be a caveat with a "before you move" line (`costmap/options/schema.py:331`); a true rule gives `caveat`, not `blocked` (`costmap/deploy/vetoes.py:160`, `costmap/options/catalogue.py:329`); `VetoHit.quota` marks the caveat (`vetoes.py:129`) and `confidence_cap` counts them as one (`vetoes.py:338`).

### Founder questions raised by the plan

| # | Question | Recommended | Needed by |
|---|---|---|---|
| FQ1 | Review gate for re-platform advice (X5) | **Decided 24 Dec 2026: (a)** re-platform only, on until (a) and (a2) pass | Answered |
| FQ2 | Narrative model (X2) | **Decided 24 Dec 2026: (a)** `claude-opus-5-5`, about $0.15–0.35 per report (our estimate; thinking tokens are billed as output) | Answered |
| FQ3 | How staff hear about build requests (X6) | **Decided 24 Dec 2026: (a)** link-only email plus the staff list | Answered |
| FQ4 | Pilot day 1 | **Decided 24 Dec 2026: (a)** week 1 on Mon 11 Jan 2027 as tabled above | Answered |
| FQ5 | T25 round-trip budget (X14) | **Decided 20 Dec 2026:** approved up to US$70, run 4–11 Jan 2027 | Answered |
| FQ6 | Per-connection limits (§2.3) | **Decided 20 Dec 2026:** (a) 50 workloads; monthly read cap = planned count × 1.25, rounded up to the next 1,000 metrics | Answered |
| FQ7 | Pilot accounts for T14, T16, T18–T21, T23 | Which clients volunteer; T23 needs an account that already has App Runner, else M31 stays "couldn't check" | Fri 8 Jan 2027 |
| FQ8 | `costmap` worker memory | **Decided 20 Dec 2026:** 1 GB for the pilot (owner action O10) | Answered |
| FQ9 | Where Price List calls come from (X3) | **Decided 20 Dec 2026:** (a) our identity, one IAM change | Answered |
| FQ10 | Server-side refusal fallback for the wording (X2) | **Decided 24 Dec 2026: (a)** enable it and store the model that served | Answered |
| FQ11 | Design parameters (X13, X14, X15) | **Decided 24 Dec 2026: (a)** 25% or $50, medium cap until T25 passes, top three for break-even | Answered |

FQ1–FQ4, FQ10 and FQ11 were answered together on 24 Dec 2026: "all approved under Waiting on you", each as the recommended option (a), as the X5 note already recorded for FQ1 and FQ11 (recorded here 31 Dec 2026, #239 review round 1). An answer decides its question; it is not the formal acceptance of the amendments that name it (state note under "Amendments").

### Routes added by the plan (to fold into §10 on acceptance)

Besides the §10 table, all behind the S5b flags (`costmap_deploy` and a per-workspace list; any other workspace gets 404 "Not available for this workspace."):

- the CloudWatch opt-in (Q14): `GET /v1/tenants/{t}/connections/{c}/map/cloudwatch` (the charge from the connection's actual plan) and `POST …/map/cloudwatch/accept` (admins, audited);
- `GET …/map/applications/{g}/moves`, `…/options/{workload}/{option}` (option detail: pillars, WA ids, steps, rollback, sources with dates, before you move), `…/report` and `POST …/report/run`;
- `POST` and `GET …/map/applications/{g}/build-requests` (X6);
- staff routes under `/v1/admin/costmap/`: the review queue and decisions (X5) and the build-request list (X6), all for platform admins with MFA and audited in the tenant's log.

The final route list, as built, goes into §10 with Task 40.

## Sources

All accessed 15 Dec 2026 unless stated. Research files: `cloudoptics-reports/costmap-s5b-research/compute-options.md`, `scaling-and-traffic.md`, `data-edge-static.md`; judge: `judge-verdict.md` (36 live fetches, 47 facts). "Unconfirmed" marks the judge's UNSUPPORTED rows. The URLs for §3.4 entries are kept for reference only.

**Compute options**
- EC2 On-Demand pricing: https://aws.amazon.com/ec2/pricing/on-demand/
- Choosing an AWS compute service (updated 13 Nov 2026): https://docs.aws.amazon.com/decision-guides/latest/decision-guides/choosing-aws-compute-service.html
- Fargate or Lambda? (updated 21 Aug 2026; stale on timeout): https://docs.aws.amazon.com/decision-guides/latest/decision-guides/fargate-or-lambda.html
- EC2 Spot: https://aws.amazon.com/ec2/spot/ ; https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html ; https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-interruptions.html
- Savings Plans: https://aws.amazon.com/savingsplans/compute-pricing/ ; Reserved Instances: https://aws.amazon.com/ec2/pricing/reserved-instances/
- Graviton: https://aws.amazon.com/ec2/graviton/ ; burstable: https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances.html
- ECS pricing: https://aws.amazon.com/ecs/pricing/ ; Fargate pricing: https://aws.amazon.com/fargate/pricing/ ; task sizes: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html ; Fargate: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/AWS_Fargate.html
- ECS Managed Instances: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ManagedInstances.html ; Express Mode: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/express-service-overview.html
- App Runner: https://docs.aws.amazon.com/apprunner/latest/dg/apprunner-availability-change.html (read 22 Dec 2026: "we do not plan to introduce new features"; M31's copy says only that) ; https://aws.amazon.com/apprunner/ (date unconfirmed)
- EKS: https://aws.amazon.com/eks/pricing/ ; https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions.html ; https://docs.aws.amazon.com/eks/latest/userguide/managed-node-groups.html ; https://docs.aws.amazon.com/eks/latest/best-practices/karpenter.html ; https://docs.aws.amazon.com/eks/latest/userguide/fargate.html ; https://docs.aws.amazon.com/eks/latest/userguide/automode.html
- Lambda: https://aws.amazon.com/lambda/pricing/ ; https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html ; https://docs.aws.amazon.com/lambda/latest/dg/lambda-concurrency.html ; https://docs.aws.amazon.com/lambda/latest/dg/snapstart.html ; https://docs.aws.amazon.com/lambda/latest/dg/lambda-managed-instances.html
- What's New: https://aws.amazon.com/about-aws/whats-new/2026/11/aws-lambda-managed-instances-scale-to-zero/ ; https://aws.amazon.com/about-aws/whats-new/2026/10/aws-lambda-web-functions/ ; https://aws.amazon.com/about-aws/whats-new/2026/06/aws-lambda-microvms/
- Lightsail, Batch, Beanstalk, Step Functions pricing: https://aws.amazon.com/lightsail/pricing/ ; https://aws.amazon.com/batch/pricing/ ; https://aws.amazon.com/elasticbeanstalk/pricing/ ; https://aws.amazon.com/step-functions/pricing/

**Scaling configuration** (base https://docs.aws.amazon.com/autoscaling/ec2/userguide/)
- asg-capacity-limits.html, as-scaling-target-tracking.html, as-scaling-simple-step.html, ec2-auto-scaling-scaling-cooldowns.html, ec2-auto-scaling-default-instance-warmup.html, ec2-auto-scaling-scheduled-scaling.html, predictive-scaling-policy-overview.html, predictive-scaling-create-policy.html, predictive-scaling-customized-metric-specification.html, ec2-auto-scaling-predictive-scaling.html, ec2-auto-scaling-metrics.html, ec2-auto-scaling-warm-pools.html, instance-refresh-overview.html, allocation-strategies.html, mixed-instances-groups-set-up-overview.html, ec2-auto-scaling-mixed-instances-groups-instance-weighting.html, ec2-auto-scaling-capacity-rebalancing.html
- https://aws.amazon.com/ec2/autoscaling/pricing/
- Application Auto Scaling: https://docs.aws.amazon.com/autoscaling/application/userguide/what-is-application-auto-scaling.html , …/aas-predictive-scaling-how-it-works.html , …/aas-create-predictive-scaling-policy.html ; https://docs.aws.amazon.com/autoscaling/application/APIReference/API_PredefinedMetricSpecification.html
- ECS: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-auto-scaling.html , …/predictive-auto-scaling.html , …/service-autoscaling-stepscaling.html
- EKS scaling: https://docs.aws.amazon.com/eks/latest/userguide/horizontal-pod-autoscaler.html , https://docs.aws.amazon.com/eks/latest/best-practices/cas.html , https://docs.aws.amazon.com/eks/latest/userguide/autoscaling.html , https://docs.aws.amazon.com/eks/latest/best-practices/cost-opt-compute.html
- Lambda concurrency: https://docs.aws.amazon.com/lambda/latest/dg/configuration-concurrency.html , …/provisioned-concurrency.html , …/monitoring-concurrency.html

**Permissions**
- Service Authorization Reference: https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html , https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelastickubernetesservice.html ; JSON form https://servicereference.us-east-1.amazonaws.com/v1/<service>/<service>.json
- https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_DescribeAutoScalingGroups.html ; https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_LaunchConfiguration.html
- https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ResponseLaunchTemplateData.html ; https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeInstanceAttribute.html
- https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_ContainerDefinition.html ; https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_DescribeTaskDefinition.html
- https://docs.aws.amazon.com/lambda/latest/api/API_GetFunction.html ; https://docs.aws.amazon.com/lambda/latest/api/API_FunctionConfiguration.html
- Repo: `infra/cloudformation/cloudoptics-access.yaml` (template 2.0.4, resource and billing role policies, export bucket 400-day expiration); `apps/api/src/cloudoptics/ingestion/source.py`, `reload.py`; migration `0053_costmap_snapshots.py` (S1 branch)

**CloudWatch and metrics**
- https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html ; https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html ; https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_limits.html ; https://aws.amazon.com/cloudwatch/pricing/ ; Price List file (publicationDate 2026-12-11): https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudWatch/current/us-east-1/index.json
- Metric pages: https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-cloudwatch-metrics.html ; https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-cloudwatch-metrics.html ; https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-metrics-and-dimensions.html ; https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-metrics.html ; https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/programming-cloudwatch-metrics.html ; https://docs.aws.amazon.com/lambda/latest/dg/monitoring-metrics-types.html ; https://docs.aws.amazon.com/AmazonECS/latest/developerguide/available-metrics.html ; https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Container-Insights-metrics-ECS.html ; https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/viewing_metrics_with_cloudwatch.html ; https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-collected-by-CloudWatch-agent.html ; https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html ; https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html ; https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-available-cloudwatch-metrics.html

**Methods, Well-Architected and Compute Optimizer**
- https://docs.aws.amazon.com/wellarchitected/latest/framework/release-notes.html ; best practices (base https://docs.aws.amazon.com/wellarchitected/latest/framework/): perf02-bp01, perf02-bp03, perf02-bp04, cost04, cost05, cost06, cost07, cost08, cost09, rel07, rel10-bp01, sus02, sus03-bp04
- https://docs.aws.amazon.com/compute-optimizer/latest/ug/what-is-compute-optimizer.html ; …/requirements.html ; …/view-ecs-recommendations.html ; …/view-idle-recommendations.html ; …/metrics.html

**Front doors, static, data and network**
- https://aws.amazon.com/elasticloadbalancing/pricing/ ; https://docs.aws.amazon.com/elasticloadbalancing/latest/application/load-balancer-limits.html ; https://docs.aws.amazon.com/elasticloadbalancing/latest/application/edit-load-balancer-attributes.html ; https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html ; https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-listeners.html
- https://aws.amazon.com/api-gateway/pricing/ ; https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html ; https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-quotas.html
- https://docs.aws.amazon.com/lambda/latest/dg/urls-configuration.html ; https://docs.aws.amazon.com/lambda/latest/dg/furls-http-invoke-decision.html
- https://aws.amazon.com/cloudfront/pricing/pay-as-you-go/ ; https://aws.amazon.com/cloudfront/pricing/ ; https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/flat-rate-pricing-plan.html
- https://aws.amazon.com/s3/pricing/ ; https://aws.amazon.com/amplify/pricing/ ; https://aws.amazon.com/amplify/amplifyhosting/
- https://aws.amazon.com/rds/pricing/ ; https://aws.amazon.com/rds/aurora/pricing/ ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html ; https://aws.amazon.com/rds/proxy/pricing/ ; https://docs.aws.amazon.com/aurora-dsql/latest/userguide/billing-metering.html
- https://aws.amazon.com/dynamodb/pricing/on-demand/ ; https://aws.amazon.com/dynamodb/pricing/provisioned/ ; https://aws.amazon.com/elasticache/pricing/ ; https://aws.amazon.com/memorydb/pricing/ ; https://aws.amazon.com/sqs/pricing/
- https://aws.amazon.com/vpc/pricing/ ; https://aws.amazon.com/privatelink/pricing/

**Added by S5b PR 4 (catalogues and prices; read 20 Dec 2026)**

These pages back catalogue entries, vetoes and the price cache built in PR 4 (plan Tasks 10-12). They were in the plan's Sources or read for a DC; Task 40 keeps them here.
- ECS service quotas (DC10, no Express Mode quota found): https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-quotas.html
- Lambda execution environment (cold start range): https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html
- DynamoDB capacity-mode switching and provisioned mode: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-switching-capacity-modes.html ; https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/provisioned-capacity-mode.html ; on-demand mode (22 Dec 2026): https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/on-demand-capacity-mode.html ; capacity modes (22 Dec 2026): https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/capacity-mode.html
- Price List Query API: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html
- GetProducts (MaxResults 1-100, FormatVersion aws_v1, NextToken): https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html
- Price List filter types (TERM_MATCH, EQUALS, CONTAINS, ANY_OF, NONE_OF): https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_Filter.html
- Price List throttling (GetProducts token bucket 10, refill 5 a second): https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html
- EC2 Spot price history (up to 90 days; AvailabilityZoneId): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeSpotPriceHistory.html ; https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_SpotPrice.html
- Move sources (Task 12), EC2 Auto Scaling: https://docs.aws.amazon.com/autoscaling/ec2/userguide/predictive-scaling-policy-overview.html ; https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-default-instance-warmup.html ; https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-scheduled-scaling.html ; https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-warm-pools.html ; https://docs.aws.amazon.com/autoscaling/ec2/userguide/allocation-strategies.html ; https://docs.aws.amazon.com/autoscaling/ec2/userguide/asg-capacity-limits.html
- Move sources (Task 12), Well-Architected PERF02-BP03 (M18 "quiet week" quote): https://docs.aws.amazon.com/wellarchitected/latest/framework/perf02-bp03.html . The best-practice pages the moves cite are listed with titles in `costmap/moves/wa_ids.yaml` (DC13: REL07 → REL07-BP01, COST05 → COST05-BP03, COST04 → COST04-BP03).
- M13 wording: the "We strongly recommend that you use target tracking scaling policies" sentence (§5) is no longer on as-scaling-target-tracking.html (read 20 Dec 2026); M13 cites the predictive-scaling page's "we recommend using target tracking scaling policies" instead.

**Added by S5b PR 8 (veto engine, #174 review; read 22 Dec 2026)**

- EC2 Instance (BlockDeviceMapping, rootDeviceName; V-LOCAL-STATE counts disks other than the root disk): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Instance.html
- ECS Docker volumes and bind mounts (V-LOCAL-STATE holds ECS on EC2 or Managed Instances, not Fargate): https://docs.aws.amazon.com/AmazonECS/latest/developerguide/docker-volumes.html ; https://docs.aws.amazon.com/AmazonECS/latest/developerguide/bind-mounts.html
- Lambda quotas (X20: concurrent executions 1,000, can be increased to tens of thousands; new accounts start lower), REST API quotas (X20: Regional and private integration timeout can be raised, edge-optimized can't): https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html ; https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html
- Aurora auto-pause blockers (V-AURORA-PAUSE: logical and binlog replication, zero-ETL, Babelfish) and the parameters to check (rds.logical_replication, binlog_format): https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraPostgreSQL.Replication.Logical.Configure.html ; https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/AuroraMySQL.Replication.MySQL.SettingUp.html
- ECS Service and CapacityProviderStrategyItem (#174 review round 2: a service created with a capacity provider strategy has no launchType; a strategy whose placing providers are only FARGATE or FARGATE_SPOT is Fargate): https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_Service.html ; https://docs.aws.amazon.com/AmazonECS/latest/APIReference/API_CapacityProviderStrategyItem.html
- EC2 InstanceTypeInfo (#174 review round 2, follow-up: instance-store volumes are local state for V-LOCAL-STATE; `instanceStorageSupported` is the documented field, not read yet): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_InstanceTypeInfo.html
- API Gateway endpoint type changes (#174 review round 2: an edge-optimized REST API over 29 s is still blocked, and the "before you move" line says AWS supports switching it to Regional, whose timeout can be raised): https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-api-migration.html
- Fargate task ephemeral storage (#174 review round 2: V-LOCAL-STATE exempts ECS on Fargate because its 20 to 200 GiB disk is disposable, not absent): https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-storage.html

**Read again 31 Dec 2026 (ADR text checked against the code, #239)**

- Lambda memory (§4.2, DC32: "At 1,769 MB, a function has the equivalent of one vCPU (one vCPU-second of credits per second)"): https://docs.aws.amazon.com/lambda/latest/dg/configuration-memory.html
- Lambda pricing (GB-seconds use 1,024 MB per GB: "Total compute (GB-s) = 360,000 * 1536MB/1024 MB = 540,000 GB-s"): https://aws.amazon.com/lambda/pricing/
- Lambda quotas (X20: "Concurrent executions | 1,000 | Tens of thousands"; "New AWS accounts have reduced concurrency and memory quotas"; the memory row repeats the 1,769 MB sentence): https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
- API Gateway REST quotas (X20: Regional and private integration timeout "Yes *", edge-optimized "No"; the footnote on the Region-level throttle quota): https://docs.aws.amazon.com/apigateway/latest/developerguide/api-gateway-execution-service-limits-table.html

**Added by S5b PR 7 (stay and tune, M13–M23; read 22 Dec 2026)**

- EC2 instance type names (M19's Graviton counterpart: the options letter "g"): https://docs.aws.amazon.com/ec2/latest/instancetypes/instance-type-names.html
- ECS task definitions for 64-bit ARM (M19 on Fargate is Linux only): https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-arm64.html
- Aurora storage configurations (DC23: Standard to I/O-Optimized once every 30 days, back at any time; DC30: the 25% rule; M23): https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html
- Re-read the same day: EKS version lifecycle (DC29; M22), Auto Scaling warm pools (M16), Lambda pricing (M21), Aurora pricing (M23).

**Changed by the #176 review (22 Dec 2026)**

- B1 (§4.6, M17): a held commitment still covers the usage a move leaves as it is (M17's On-Demand base), so the freed part is min(covered − kept, moved), at least 0; `bill.commitment_covered_usd` is a 730-hour month, and without it the commitments are taken to cover all they can.
- B2 (M17): not offered on a group with a warm pool: "Warm pools don’t support Spot Instances within mixed instance groups." (https://docs.aws.amazon.com/autoscaling/ec2/userguide/ec2-auto-scaling-warm-pools.html, read 22 Dec 2026). Unread, M17 is couldn't check "scaling".
- I2 (M22): extended-support hours missing from the bill are none only when the bill was read (`bill.read`, set by Task 25); otherwise unknown, so M22 is couldn't check "bill". M22's detect now also requires an EKS cluster (`workload.kind == 'eks_nodegroup'`), so other workloads never show it.
- I3: `node.az_ids` (M17), `node.ebs_gb_per_instance` (M16) and `node.db_class` (M23) are declared in facts.yaml and produced by Task 25 from the snapshot; until then a missing one is couldn't check `not_read_yet` ("We don't read this setting from your account yet…"), not "price not cached" or "refresh the map", which would not clear it. `scaling.default_warmup_s` is declared (DescribeAutoScalingGroups `DefaultInstanceWarmup`, from `tune.scaling_facts`).
- I4 (M19): the Graviton twin keeps series, size and options, with the same vCPUs and memory; the same generation or newer wins over an older one (m7i to m7g, not m6g), then the cheapest. The detect reads its own fact `price.arm_twin`. From t2 the card warns that T4g launches as unlimited: "If the average CPU usage over a 24-hour period exceeds the baseline, you incur charges for surplus credits." (https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-unlimited-mode.html, read 22 Dec 2026). The twin is worked out once per configuration.
- I5 (M14): the 95th percentile is over the stored hours (30 days today, 8 weeks once stored); below 8 weeks of stored hours M14 is at most medium (§5 M14 updated). A test with demand that varies within each hour of the week pins the 95th percentile.
- I1 (§4.4, A7): the tuned present is `TunedPresent(config, offset_draws, offset_moves)`: the last kept move's configuration plus, per draw on the same draws, the savings of kept moves the configuration can't hold (M17's Spot share; the bill-based M21, M22, M23). Its month is `month(config) − offset_draws`, so a re-platform saving measured from it never counts a tune saving twice.
- Minor (M19 on an old template): a present we couldn't build (scaling settings unread) no longer stops M19, which needs no scaling settings: it is priced from the snapshot's instance type (`node.instance_type`, declared; Task 25 produces it) or an x86 Fargate service, and the billed quantities. Without the instance type it is couldn't check with the present's reason.
- Minor (M23, DC30): detect at an I/O share of 25% or more (`>= 0.25`), per "when your I/O spending is 25% or more"; a cluster already on I/O-Optimized that is cheaper there is not shown.
- Minor (M18): below 28 days of history M18 is not shown at all (it was listed with a reason), whatever the gate says.
- Minor (mark as done): the route reads the application again after it takes the connection's group lock (404 "Group not found" if a change that held the lock removed it); the undo also filters on `tenant_id`; a test holds the lock and checks the route waits.
- Minor (day rate, Q11): when the day rate can't be converted for the report day (a manual rate too old to carry forward, or none), the report keeps the amount and records `reason: fx_rate_missing` with its words (`DAY_RATE_REASON`), instead of dropping it silently; one-off costs are the cash part only and there is no payback. Deliberate deviation (X11): the day rate is set on `PATCH /v1/tenants/{t}` and is not held back when deployment advice is off for the workspace, since it is a workspace setting the report reads only when advice is on.

**Changed by the #177 review (22 Dec 2026)**

- B1 (§4.6): with a held commitment still live and the bill's effective and list cost for the app not read, a re-platform move is couldn't check `present_discount` (fail closed: without the present's discount the saving favours the move). It clears once Task 25 passes the app's bill lines.
- I2 (§4.5): break-even compares effective costs, the present's discount and the tuned-present offset on its curve and the alternative's commitment change on its curve. A crossing or an "always cheaper" whose side disagrees with the saving's sign is not reported.
- I1 (§6.1, X14): the round-trip caps come from `map_judge_run (kind = 'roundtrip')` rows of one workspace, the one that owns the staging connection (setting `costmap_roundtrip_workspace`), read under the scheduler's policy `scheduler_roundtrip_read` (migration 0069). Unset, the caps stay medium. Caps are per (move, target option): a failed ASG-to-Fargate trip caps M24 on Fargate and on Express Mode at low; a pass lifts only Fargate. M25 stays at most medium while its catalogue rule caps it, until an (a2) round trip passes.
- Fargate task sizes: 32 vCPU with 60, 120 or 244 GB is added (https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html, read 22 Dec 2026).
- Ranking: options with no effort data rank last; the saving per day is never the whole saving when effort is 0.
- Copy: a reason key shared by the tune and move cards has one wording.

**Added by S5b PR 9a (the planner and the joined facts, plan Task 25; read 23 Dec 2026)**

- `node.instance_type`: DescribeInstances `InstanceType`; with no instance node, the group's own list, Auto Scaling `Instance.InstanceType` ("The instance type of the EC2 instance."; https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_Instance.html).
- `node.az_ids`: Auto Scaling `AutoScalingGroup.VPCZoneIdentifier` ("One or more comma-separated subnet IDs for the Auto Scaling group."; https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_AutoScalingGroup.html) mapped through EC2 `Subnet.availabilityZoneId` ("The AZ ID of the subnet."; https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Subnet.html). A subnet the snapshot doesn't hold makes the fact unknown, never a partial list.
- `node.ebs_gb_per_instance`: the root volume is the `InstanceBlockDeviceMapping` (`deviceName`, `ebs`; https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_InstanceBlockDeviceMapping.html) whose device name is the instance's `RootDeviceName`; the collector keeps its volume ID as `RootVolumeId`. Unknown when any instance's root volume can't be told.
- `node.db_class`, `node.db_engine`, `node.db_licence`: RDS `DBInstance.DBInstanceClass`, `Engine` and `LicenseModel` ("This setting doesn't apply to Amazon Aurora or RDS Custom DB instances."; https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBInstance.html). Aurora therefore has no licence fact. An RDS reservation's engine and licence are compared through `commitments.carries_over`; no re-platform move targets RDS or Aurora yet, so the comparison is wired but not yet reached.
- `workload.ddb_mode` and `workload.kind = dynamodb`: DynamoDB `BillingModeSummary.BillingMode` (`PROVISIONED | PAY_PER_REQUEST`; https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BillingModeSummary.html). The page says "You may need to switch to on-demand mode at least once in order to return a `BillingModeSummary` response", so a missing summary is unknown, not provisioned (fail closed). *Fix round 1 (23 Dec 2026):* without a summary the table's `ProvisionedThroughput` read and write capacity units tell the mode: `ProvisionedThroughputDescription` says "For a table or global secondary index that uses on-demand capacity mode (`PAY_PER_REQUEST`), this value is `0`, because on-demand mode does not use provisioned throughput." (https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_ProvisionedThroughputDescription.html, read 23 Dec 2026), and `ProvisionedThroughput` gives both units "Minimum value of 1" (https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_ProvisionedThroughput.html, read 23 Dec 2026; `TableDescription.ProvisionedThroughput`, https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_TableDescription.html, read 23 Dec 2026). Both units above 0 is provisioned, both 0 is on-demand; a missing unit, or one 0 and one not, stays unknown.
- `node.alb_sole_user`: from the map's `targets` edges (load balancer to target group to target), read with bare parameters (PG 16.16 FORCE RLS planning); unknown with no ALB. *Fix round 1 (23 Dec 2026):* it fails closed. Each target group's `Targets` list (DescribeTargetHealth) is compared with the `targets` edges made from it: a group whose list wasn't read, a target without an Id, or fewer edges than distinct targets seen (an IP target in a peered VPC or on premises, a target not in the snapshot) makes the load balancer's reach unknown, so `node.alb_sole_user` is unknown, never true; one target outside the workload is false.
- Bill facts over a 730-hour month (`commitments` counts a month that way): the snapshot's cost period is scaled by 730 / (days × 24). An effective, list or covered sum is left out when any summed line lacks it (X9: never a partial sum). `bill.qty:<driver>` is the usage of the lines each driver of the workload's option names; more than one SKU, or different drivers across variants, leaves it out (fail closed). *Fix round 1 (23 Dec 2026):* `bill.read` is true only when every line was told apart under the workload's option (`Billed`): when the option's price rows are stale, failed to refresh or are missing in the Region, a line may be theirs, so the bill is unread and M22 is couldn't check, never zero extended-support hours.
- Commitment days for re-platform (worst case): the freed commitment is the whole absorb, other use is 0, over the last 30 days from the rate card's day; covered from the bill, else hourly × 24 × days.
- The break-even budget is the report's: it starts when the report job starts (`time.monotonic`) and is shared by all workloads, so a large application can't run past its report timeout.
- ~~Accepted approximation: the plan's present month is the billed 30-day cost, while the savings are 730-hour months.~~ *Fix round 1 (23 Dec 2026):* every month is a 730-hour month. The present is the bill period's cost scaled by 730 / (days × 24), as the bill facts are; the plan stores `period_days`, with `present_reason = short_bill_period` when the period is under 14 days. The Monte Carlo draws are 720-hour (30-day) months: each simulated cost is scaled by 730 / 720 before it is a saving, a tuned present or a break-even point (`simulate.per_month`), so draws, bill-based moves and the present add up in one unit. *Platform-facts PR (23 Dec 2026):* the break-even curves are scaled the same way, each `cost_at_k` part by 730 / 720 (`replatform._Month`), so the 730-hour shifts added to them (the present's bill discount, the kept tune moves' offset, the alternative's commitment change) are in the curves' unit and a curve at k = 1 is exactly the cost the saving reads. Scaling curves and shifts alike moves no crossing; before, only the shifts were 730-hour. Bill-based moves (M19, M21-M23) count in the totals even when a workload has no draws.
- The planner runs in a thread the job's `asyncio.timeout` can't stop, so it checks the job's own stop time (report start + `REPORT_TIMEOUT_S`, `time.monotonic`) between steps and stops with `PlanTimeoutError`; the break-even curves get the earlier of that and their own deadline. The report is then saved with the timeout's note.
- A workload stored over the profiling limit is never profiled again: it is in the plan with `profile_outdated_over_limit` and no moves or options (the report reads no lines for it), besides Task 41's `workloads_over_limit` line.

**Added by the platform-facts PR (`node.platform`, `node.gpu_family`; read 23 Dec 2026)**

- `node.platform`: DescribeInstances `Instance.platform` ("The platform. This value is `windows` for Windows instances; otherwise, it is empty."; valid value `windows`) and `platformDetails` ("The platform details value for the instance."), https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Instance.html. Its values are the AMI billing fields, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/billing-info-fields.html ("Sample data: usage operation by platform": Linux/UNIX, Red Hat BYOL Linux, Red Hat Enterprise Linux, ... with HA, SUSE Linux, Ubuntu Pro, Windows, Windows BYOL, Windows with SQL Server ..., and the SQL Server rows). Only the two plain rows map (#186 review, fail closed): `linux` for "Linux/UNIX" with no Windows flag, `windows` for "Windows" (the flag, when present, agrees). Every other value is unknown: a licence-included or BYOL OS (Red Hat Enterprise Linux, with HA or SQL Server, Red Hat BYOL Linux, SUSE Linux, Ubuntu Pro, Windows BYOL, Windows with SQL Server), a value not in the table, a contradiction, or no details. Moving a licensed OS to Fargate, Lambda or Graviton drops its licence, and pricing it as plain Linux drops its OS fee (the workload's price mismatch doesn't stop re-platform: `rank` checks the application gate only), so those workloads detect no M24, M25 or M28 and their present keeps the "operating system assumed Linux" note. *Follow-up:* a licensed-OS platform value priced with the Price List `operatingSystem` and `licenseModel`, and a licence veto for M24, M25 and M19. A workload's value is the one every scanned instance agrees on; no instance, an unknown one, or two that differ: unknown (fails closed). The network collector keeps both fields; DescribeInstances was already called and allowed, so no permission changes.
- `node.gpu_family`: the instance type's family against AWS's instance type specifications, https://docs.aws.amazon.com/ec2/latest/instancetypes/ (`ac.html`, accelerated computing: every family there is its own GPU family, GPUs and also Inferentia, Trainium, FPGA, Gaudi, AI 100 and VT1, none of which Fargate or Lambda run; `gp.html`, `co.html`, `mo.html`, `so.html`, `hpc.html`, and `pg.html`'s rows without an accelerator: `""`, no GPU; `pg.html`'s G3 ("1 x NVIDIA M60 GPU") and P3dn ("8 x NVIDIA V100 GPU"): GPU). A family in no table (older ones such as p2, p3, g2, f1, or one launched after 23 Dec 2026) is unknown, so V-GPU blocks as unknown and M24/M25 stay undetected. `costmap/instance_facts.py` holds the two tables. A DescribeInstanceTypes `GpuInfo` collector is the follow-up that removes the table: the customer's resource role is allowed `ec2:DescribeInstanceTypes` (resource-role.yaml, cloudoptics-access.yaml), the map role is not; it would go through `permissions.ROLE_OPERATIONS["resource"]`, with no template change.

**Added by S5b PR 11 (the daily drift check, plan Task 37; read 24 Dec 2026)**

- Procrastinate (installed 3.12.0): "Ensure tasks don't accumulate in the queue" ("a specific set of jobs can never appear more than once in the queue"; only `todo` jobs count), https://procrastinate.readthedocs.io/en/stable/howto/advanced/queueing_locks.html; "Ensure jobs run sequentially and in order" (`lock_mode` "ordered", the default: "the jobs behind an "ordered" job start after it, even while it's scheduled for later"; "mutex" "behaves exactly like "ordered", except that a job scheduled for the future steps aside"), https://procrastinate.readthedocs.io/en/stable/howto/advanced/locks.html; "Launch a job in the future" ("If a job is configured with a date in the future, it will run at the first opportunity after that date."; `schedule_at`), https://procrastinate.readthedocs.io/en/stable/howto/advanced/schedule.html; "Launch a task periodically" ("the database is responsible for making sure deferring only happens once per period, even with multiple workers"), https://procrastinate.readthedocs.io/en/stable/howto/advanced/cron.html.
- PostgreSQL 16, INSERT ... ON CONFLICT ("ON CONFLICT DO UPDATE guarantees an atomic INSERT or UPDATE outcome"; "Only rows for which this expression returns true will be updated, although all rows will be locked when the ON CONFLICT DO UPDATE action is taken"), https://www.postgresql.org/docs/16/sql-insert.html; row security ("a table owner can choose to be subject to row security with ALTER TABLE ... FORCE ROW LEVEL SECURITY"; "Superusers and roles with the BYPASSRLS attribute always bypass the row security system"), https://www.postgresql.org/docs/16/ddl-rowsecurity.html.
- Python `decimal`: `quantize` ("Return a value equal to the first operand after rounding and having the exponent of the second operand"), `ROUND_HALF_EVEN`, and `localcontext` (each thread has its own current context), https://docs.python.org/3/library/decimal.html.
- NumPy v2.5 `SeedSequence` (`entropy`: "The entropy for creating a SeedSequence. All integer values must be non-negative."; `spawn_key`: "An additional source of entropy based on the position of this SeedSequence in the tree"), https://numpy.org/doc/stable/reference/random/bit_generators/generated/numpy.random.SeedSequence.html; the drift check reuses the report's streams (X10) unchanged.
- Google SRE book, "Practical Alerting" ("the rules allow a minimum duration for which the alerting rule must be true before the alert is sent"; "Typically, this duration is set to at least two rule evaluation cycles"), https://sre.google/sre-book/practical-alerting/; "Monitoring Distributed Systems" ("Email alerts are of very limited value and tend to easily become overrun with noise"), https://sre.google/sre-book/monitoring-distributed-systems/; SRE workbook "Alerting on SLOs" (detection time, reset time; "If the metric even momentarily returns to a level within SLO, the duration timer resets."), https://sre.google/workbook/alerting-on-slos/. The entry and exit runs plus the +10%/+3% band are the duration and hysteresis these describe; the digest line is weekly, never an email per event.

**Added by S5b PR 11b (3d-37b: the crossed-option swap on a week of readings, then the long window in round 6; read 24 Dec 2026)**

- AWS Compute Optimizer, "Rightsizing recommendation preferences", Lookback period ("We recommend that you set a lookback period that captures critical signals from your workload utilization history."; "you can choose from the following lookback period options: 14 days (default), 32 days, or 93 days"; "If you have monthly cycles, the 32-day lookback period can capture monthly workload patterns."), https://docs.aws.amazon.com/compute-optimizer/latest/ug/rightsizing-preferences.html; "Enhanced infrastructure metrics" ("extends the lookback period for utilization metrics to up to 93 days. The default period is 14 days. With a longer history of utilization data, Compute Optimizer can make more accurate right-sizing recommendations."), https://docs.aws.amazon.com/compute-optimizer/latest/ug/enhanced-infrastructure-metrics.html. The swap window spans the cycle it must see, as the 32-day option spans a month; we copy the principle, not their day counts.
- AWS Cost Anomaly Detection, "Detecting unusual spend with AWS Cost Anomaly Detection" ("You can evaluate your spend patterns using machine learning methods to minimize false positive alerts. For example, you can evaluate weekly or monthly seasonality and natural growth."), https://docs.aws.amazon.com/cost-management/latest/userguide/manage-ad.html: a weekly cycle is a normal shape of AWS spend, not a change to act on.
- Google SRE workbook, "Alerting on SLOs", Approach 2 "Increased Alert Window" ("By increasing the window size, you spend a higher budget amount before triggering an alert."; pros: "Better precision than the previous example: by ensuring that the error rate is sustained for longer"; cons: "Very poor reset time"), https://sre.google/workbook/alerting-on-slos/: the 7-reading mean buys precision (no weekly flap) with detection time (up to 7 readings); the long window buys more (no flap on a cycle of up to four weeks) with more (up to 28 readings).
- Round 6 (read again 24 Dec 2026): AWS Compute Optimizer, "Rightsizing recommendation preferences", Lookback period, the same page as above ("If you have monthly cycles, the 32-day lookback period can capture monthly workload patterns."), https://docs.aws.amazon.com/compute-optimizer/latest/ug/rightsizing-preferences.html: the precedent for a window about a month long. The 28 readings, the 0.05 band and the flip counts are ours (X16 1(d) round 6, from the tests and the sweep), not AWS's.

**Added by S5b PRICES (T17 and DC21 for cross-AZ transfer; one Price List version per group; read 26 Dec 2026; review round 1 read 31 Dec 2026)**
- AWS Price List, "Reading the service price list file for an AWS service", service price list definitions (`version`: "An attribute that tracks the version of the service price list file. Each time a new file is published, it contains a new version number. For example, `20150409022205` and `20150910182105`."; `publicationDate`: "The date and time in UTC format when a service price list file was published. For example, `2015-04-09T02:22:05Z` and `2015-09-10T18:21:05Z`."; read 31 Dec 2026), https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/reading-service-price-list-file-for-services.html
- EC2 On-Demand pricing, the same section, read again 31 Dec 2026 from the page's HTML ("IPv4: Data transferred "in" to and "out" from public or Elastic IPv4 address is charged at $0.01/GB in each direction."; "IPv6: Data transferred "in" to and "out" from an IPv6 address in a different VPC is charged at $0.01/GB in each direction."), https://aws.amazon.com/ec2/pricing/on-demand/
- AWS Billing and Cost Management quotas, Price List Query API (GetProducts: a token bucket of 10, refilled at 5 a second, per account and Region; read by the reviewer 31 Dec 2026), https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/billing-limits.html

- EC2 On-Demand pricing, "Data Transfer within the same AWS Region" ("Data transferred "in" to and "out" from Amazon EC2, Amazon RDS, Amazon Redshift, Amazon DynamoDB Accelerator (DAX), Amazon ElastiCache instances, and Elastic Network Interfaces across Availability Zones in the same AWS Region is charged at $0.01/GB in each direction."; read from the page's HTML), https://aws.amazon.com/ec2/pricing/on-demand/
- AWS Data Exports (CUR) user guide, "Understanding data transfer charges" ("Data transfer between Availability Zones in the same AWS Region have a UsageType of `{Region}-DataTransfer-Regional-Bytes`."; "For a given resource, you're charged for both inbound and outbound traffic in a data transfer within an AWS Region. This means for each resource metered, you'll see two `DataTransfer-Regional-Bytes` line items for each data transfer."; usage types without a Region prefix are US East (N. Virginia)), https://docs.aws.amazon.com/cur/latest/userguide/cur-data-transfers-charges.html
- AWS Price List bulk files, "Getting price list files manually" (`https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<serviceCode>/<version>/<regionCode>/index.json`; "The `current` version points to the latest version of the price list files"), https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-the-aws-price-list-bulk-api-fetching-price-list-files-manually.html
- AWSDataTransfer offer, version 20261216201215 (published 2026-12-16T20:12:15Z), eu-west-2, eu-west-1, us-east-1 and af-south-1, fetched 26 Dec 2026: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/eu-west-2/index.json (and the same path for each Region)

**Added by PRICES-2 (one SKU per variant; #239 follow-ups n1–n4; read 31 Dec 2026)**
- API Gateway, CreateStage, `cacheClusterSize` ("The stage's cache capacity in GB."; "Valid Values: 0.5 | 1.6 | 6.1 | 13.5 | 28.4 | 58.2 | 118 | 237"), https://docs.aws.amazon.com/apigateway/latest/api/API_CreateStage.html
- Amazon RDS, CreateDBInstance (`Engine` valid values, including `aurora-mysql`, `aurora-postgresql`, `mariadb`, `mysql`, `postgres`; `LicenseModel`: "RDS for MariaDB - general-public-license", "RDS for MySQL - general-public-license", "RDS for PostgreSQL - postgresql-license"; `MultiAZ`: "This setting doesn't apply to Amazon Aurora"), https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_CreateDBInstance.html
- Amazon RDS, DBInstance (`LicenseModel` "doesn't apply to Amazon Aurora"; `Engine`) and DBCluster (`StorageType`: "The storage type associated with the DB cluster"), https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBInstance.html and https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBCluster.html
- Amazon Aurora pricing (I/O-Optimized: no charge for read and write I/O; "Aurora serverless measures database capacity in Aurora Capacity Units (ACUs) billed per second."), https://aws.amazon.com/rds/aurora/pricing/
- Amazon RDS Proxy pricing ("RDS Proxy is priced per vCPU per hour"; per ACU-hour for Aurora Serverless), https://aws.amazon.com/rds/proxy/pricing/
- Amazon CloudFront pay-as-you-go pricing ("You will only be charged fees specific to the edge locations from which the content was actually delivered"; the "South Africa, Kenya, Nigeria, Egypt, and Middle East" and "Europe, Israel, and Türkiye" columns), https://aws.amazon.com/cloudfront/pricing/pay-as-you-go/ ; CloudFront pricing ("Viewers anywhere in the world connect to one of CloudFront's hundreds of edge locations nearest to them"), https://aws.amazon.com/cloudfront/pricing/
- AWS Price List bulk offers fetched 31 Dec 2026 (no credentials): AmazonRDS 20261218175724 (2026-12-18T17:57:24Z), AmazonApiGateway 20261210175445 (2026-12-10T17:54:45Z), AmazonCloudFront 20261218175304 (2026-12-18T17:53:04Z, the global file: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudFront/current/index.json), each for eu-west-2, eu-west-1, us-east-1 and af-south-1, e.g. https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/af-south-1/index.json
- AWS Price List Query API, GetProducts and Filter (`TERM_MATCH`, `CONTAINS`; "Matching isn't case sensitive for any filter type"), https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_Filter.html
- PostgreSQL 16, "WITH Queries" §7.8.2 Recursive Queries ("Using RECURSIVE, a WITH query can refer to its own output"), https://www.postgresql.org/docs/16/queries-with.html ; "CREATE INDEX", building indexes concurrently ("PostgreSQL supports building indexes without locking out writes."), https://www.postgresql.org/docs/16/sql-createindex.html ; "Using EXPLAIN" (`ANALYZE`, `BUFFERS`), https://www.postgresql.org/docs/16/using-explain.html

**Standards followed by the build**
- `.superpowers/sdd/2026-12-15-costmap-s1-aws/standards.md` (S1–S17) and its sources.

**Where sources disagreed, and what we follow**
- **Lambda timeout:** the quotas page wins over the stale decision guide.
- **EKS Auto Mode US East fee:** the confirmed row is used for reference; the Price List decides.
- **Savings Plans:** "up to" figures are maxima; the ECS 17–26% / 52% figures are discarded.
- **Amplify:** the two pricing pages disagree, so Amplify is not priced.
- **NAT:** VPC-page prices are Ohio examples; the Price List decides.
- **Cross-AZ transfer:** the Price List lists `IntraRegion-xAZ-In` / `-Out` at 0.00 beside the 0.01 `DataTransfer-Regional-Bytes` product. The CUR guide and the EC2 page both name the charged one; we price that (§3.3).
