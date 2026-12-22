# T25: staging round trip (ADR-024 §8, judge (a2))

This test checks how well Cloudoptics translates cost from one deployment model to another. The
same synthetic load runs for 7 days on three deployments of one test service in the **staging
account**. Cloudoptics profiles deployment A (servers) and predicts the cost of B (Lambda) and C
(Fargate). PR 12b-2 compares those predictions with B's and C's billed list cost for compute
only (X16, below). The judge passes
when the prediction is within ±15% and the billed figure lies inside the predicted P10–P90 range.

- **Approved:** founder, 20 Dec 2026. Up to **US$70**, run 4–11 Jan 2027, staging account only.
- **Who runs it:** the owner (O3). Nothing here is deployed by CI or by an implementer.
- **Tags:** every resource carries `cloudoptics:roundtrip=t25` and
  `cloudoptics:deployment` = `asg`, `lambda`, `fargate`, `loadgen` or `base`. The templates set
  both, and every deploy command below adds them as stack tags too.

| Stack | Template | What it is |
|---|---|---|
| `cloudoptics-rt-base` | `base.yaml` | VPC, all IAM roles, the CloudFormation service role, the $70 budget alarm and the teardown timer. Deployed first and deleted last, by hand. |
| `cloudoptics-rt-asg` | `asg-alb.yaml` | **A.** 2–4 `t4g.small` instances (Amazon Linux 2023, arm64, unlimited credits, detailed monitoring) behind an internal ALB, target tracking at 50% CPU. One service process per vCPU. |
| `cloudoptics-rt-lambda` | `lambda-alb.yaml` | **B.** The same code as an arm64 Lambda function behind its own internal ALB |
| `cloudoptics-rt-fargate` | `fargate-alb.yaml` | **C.** The same code on Fargate ARM64 (0.5 vCPU, 1 GB, 2–4 tasks) behind its own internal ALB. Optional, but it fits the budget (below). |
| `cloudoptics-rt-loadgen` | `loadgen/loadgen.yaml` | The load generator: a Lambda function in the VPC that EventBridge Scheduler calls once a minute |

The service code is `service.py`. It answers `GET /work?n=` with `n` rounds of SHA-256, a fixed
amount of CPU per request. `embed.py` copies it into all three templates, and a test checks that
the three copies are identical. The load generator is `loadgen/handler.py`.

## The load

The load is set by the loadgen stack parameters, and the defaults are the test.

- **Daily shape.** About 3 requests a second at 04:00 UTC, rising to about 8 at 16:00 UTC
  (`BaseRps`, `PeakRps`).
- **Spikes.** Two spikes a day, each 20 minutes at 4× the rate (`SpikeX`). One starts within 30
  minutes of 09:00 UTC and the other within 30 minutes of 19:00 UTC. The seed sets where.
- **Noise.** ±10% per minute, from the seed.
- **Reproducible.** The number of requests in each minute is a pure function of `Seed` (default
  `t25-2027-01`) and the minute. Rerunning with the same seed sends the same requests minute by
  minute. Every deployment gets the same requests, at the same moments.
- **Warm-up.** The rate ramps up linearly over the first `RampMin` = 30 minutes. Leave the warm-up
  out of the analysis.
- **Work per request.** `WorkN` SHA-256 rounds, default 20,000. Before the run it is set so a
  request costs about **40 ms of CPU on A** (step 4b, "Calibrate WorkN").
- **What scales.** At 40 ms a request, the evening spike (about 30–35 requests a second) needs
  about 1.4 vCPU. On A that is about 35% of the two instances' 4 vCPUs, under the 50% target, so
  **A normally stays at 2 instances**; its profile is still a valid present to price. On C it is
  140% of the two tasks' 1 vCPU, so **C scales out during spikes** (to at most 4 tasks, 2 vCPU).
  B scales by itself. A runs one service process per vCPU, so its CPU can reach 100%; one
  Python process alone would stop at 50% on a 2-vCPU instance.
- **Requests per deployment.** With the defaults, from 2027-01-04T10:00Z for 7 days: **3,630,767
  requests** (pinned by `tests/test_roundtrip_loadgen.py`). The total depends on `RunStart`
  (the daily curve is fixed to UTC), so a different start gives a slightly different total; the
  JSON log lines record the actual count per minute.
- **Ends.** No request is sent before `RunStart` or from `RunEnd` on. The schedule has the same
  start and end dates. It never retries, because a retry would send a minute twice.
- **Logs.** Each minute writes one JSON line to `/aws/lambda/cloudoptics-rt-loadgen`: `planned`,
  and `ok`, `err`, `unsent` and `p50_ms` per deployment. `unsent` counts requests that could not
  start within 5 seconds of their due time; each deployment has its own 32 workers, and a request
  times out after 5 seconds. Lambda async retries are off, so a minute is never replayed.

## What the comparison measures (X16)

Judge (a2) tests the **compute translation** only: the simulator's step from A's measured load to
B's and C's compute. So PR 12b-2 compares, for each pair, **compute line items only**, on both
sides. The prediction leaves out the same lines it compares against. A bill line counts when its
`cloudoptics:roundtrip` tag is `t25`, its `cloudoptics:deployment` tag names the deployment, and
its usage type is in that deployment's list. Usage types carry a Region prefix outside us-east-1
(for example `EUW2-`), so PR 12b-2 matches on the part after the prefix.

| Deployment | Tag | Included usage types (compute) |
|---|---|---|
| A, servers | `cloudoptics:deployment=asg` | `BoxUsage:t4g.small` (instance hours), `CPUCredits:t4g` (unlimited surplus credits), `EBS:VolumeUsage.gp3` (the instances' volumes) |
| B, Lambda | `cloudoptics:deployment=lambda` | `Request-ARM`, `Lambda-GB-Second-ARM` |
| C, Fargate | `cloudoptics:deployment=fargate` | `Fargate-ARM-vCPU-Hours:perCPU`, `Fargate-ARM-GB-Hours` |

**Excluded from both sides:**
- the load balancers (`LoadBalancerUsage`, `LCUUsage`);
- public IPv4 (`PublicIPv4:InUseAddress`);
- `DataTransfer` lines;
- CloudWatch (logs, alarms and A's detailed monitoring);
- EventBridge Scheduler, SNS and the budget;
- everything tagged `cloudoptics:deployment=loadgen` or `base`.

The front door is priced elsewhere in ADR-024 (§6.2 front-door assemblies), so it isn't part of
this translation. The Lambda and Fargate usage types above are as the AWS Price List names them
(files published 10 Dec 2026). The EC2 and EBS ones are the forms AWS bills use; PR 12b-2 checks
all of them against the first settled CUR day before comparing. A tagged line of A that is in
neither list stops the whole comparison; one of B or C (for example a Lambda free-tier line
billed as `Global-Lambda-GB-Second-ARM`, which carries no Region prefix) is that pair's no
verdict, with the usage type in the reason, and the other pair is still judged. Such a line is
never dropped: leaving out a free-tier line would understate B's bill.

## Cost: our estimate, and the guards

These are **our estimate**, not a quote. They use Price List rates published 10 Dec 2026 (ELB,
ECS, Lambda) and 19 Dec 2026 (EC2), read 20 Dec 2026, for 168 hours. The bill decides.

| Item | us-east-1 | eu-west-2 | Ceiling assumption |
|---|---|---|---|
| 3 ALBs, hours | $11.34 | $13.34 | |
| 3 ALBs, LCUs (≈0.3 LCU each on average) | $1.21 | $1.27 | 0.5 LCU: $2.02 / $2.12 |
| EC2, 2 × t4g.small | $5.64 | $6.32 | 4 instances all week: $11.29 / $12.63 |
| EC2 surplus CPU credits (unlimited mode) | ≈$0 | ≈$0 | every request's CPU billed as surplus at 100 ms: $5.04 |
| EC2 detailed monitoring (≈7 metrics × $0.30/month, prorated) | $0.97 | $0.97 | 4 instances: $1.93 |
| EBS, 2 × 8 GB gp3 | ≈$0.30 | ≈$0.30 | ≈$0.60 |
| Lambda B: 3.63M requests, 70 ms at 1 GB | $4.11 | $4.11 | 200 ms each: $10.41 |
| Fargate C, 2 tasks × (0.5 vCPU, 1 GB) | $6.64 | $7.63 | 4 tasks all week: $13.27 / $15.26 |
| Fargate public IPv4, 2 × $0.005/h | $1.68 | $1.68 | 4 tasks: $3.36 |
| Load generator, 62 s × 512 MB each minute | $4.17 | $4.17 | |
| Alarms, logs, scheduler, SNS (free tier) | ≈$0.20 | ≈$0.20 | ≈$0.30 |
| **Total** | **≈$36** | **≈$40** | **≈$64 / ≈$69** |

The ceiling column assumes each deployment sits at its capacity limit for the whole week, every
Lambda request takes 200 ms, and every request's CPU on A is billed as surplus credit. Even then
the total stays under the approved $70, though in eu-west-2 only just; prefer us-east-1 if both
are possible, and don't start the run if step 4b measures more than 50 ms per request on A.

**Why surplus credits are bounded.** Unlimited mode bills surplus credits only when an instance's
24-hour average CPU is above its baseline, and the surplus can't exceed the CPU the load actually
uses. The whole week's load is 3.63M requests × 40 ms ≈ 40 vCPU-hours; at 100 ms it would be
≈101 vCPU-hours. We bound it at $0.05 per vCPU-hour, the rate in the AWS guide's T3 example; the
T4g rate is on the EC2 On-Demand pricing page (check it on 4 Jan). At 40 ms the instances stay
well under the baseline on average, so we expect no surplus charge.

Six guards keep it bounded:

1. **Capacity ceilings.** At most 4 instances and at most 4 Fargate tasks. The instances use
   **unlimited** CPU credits, so a new instance isn't throttled; the surplus they can bill is
   bounded by the load's CPU (above). The ALBs are **internal**, so they use no public IPv4
   addresses, and there is no NAT gateway.
2. **Time ceiling for the load.** The schedule stops at `RunEnd` (11 Jan 08:00 UTC), and the
   function sends nothing outside the run window.
3. **Teardown timer.** At `TeardownAt` (11 Jan 09:00 UTC), four one-time EventBridge Scheduler
   schedules in the base stack call CloudFormation `DeleteStack` on the four run stacks.
   CloudFormation deletes them with the stack's service role, so the scheduler's own role needs
   nothing but `cloudformation:DeleteStack` on those four stacks. No template sets a
   `DeletionPolicy`, so nothing is retained.
4. **Failed-delete alarm.** An EventBridge rule in the base stack emails `AlertEmail` (through
   the SNS topic `cloudoptics-rt-alerts`) as soon as any `cloudoptics-rt-*` stack reaches
   `DELETE_FAILED`, `ROLLBACK_FAILED` or `UPDATE_ROLLBACK_FAILED`, so a stuck teardown is known
   within minutes, not when the budget catches up.
5. **Budget alarm.** The budget `cloudoptics-rt-t25` covers the whole staging account's monthly
   cost, with a $70 limit. It emails `AlertEmail` at 50% and 80% of actual spend and at 100% of
   forecast spend. It counts the account's other spend too, so it fires earlier, never later.
   Credits and refunds are left out of the budget (AWS counts both by default), so a credit
   can't hide the run's spend. The 50% and 80% **actual** alerts are the real ones: a forecast
   needs some spend history before it means much. Budgets data refreshes up to three times a
   day, so this is the backstop, not the brake.
6. **The base stack costs nothing** after the teardown: VPC, internet gateway, roles, schedules
   and budget are free. Delete it anyway (step 7).

## Runbook for Mon 4 Jan 2027

You need AWS CLI v2 and administrator credentials for the staging account (202951752028). Run the
commands from the repo root at the merged commit. Use bash or Git Bash.

**0. Before 4 Jan.**
- Choose the Region and two Availability Zones. In us-east-1, avoid the zone whose ID is
  `use1-az3`: Fargate ARM64 isn't offered there. To check the IDs, run
  `aws ec2 describe-availability-zones --query "AvailabilityZones[].[ZoneName,ZoneId]"`.
- Confirm that the staging connection in Cloudoptics has the CloudWatch opt-in on, so deployment A
  gets profiled.

**1. Set the variables.**

```bash
export AWS_REGION=eu-west-2            # the staging Region
export AZS=eu-west-2a,eu-west-2b       # two zones in that Region
export ALERT=you@example.com           # who gets the budget emails
export ROLE=arn:aws:iam::202951752028:role/cloudoptics-rt-cfn
```

**2. Deploy the base stack** with your own identity. It creates named IAM roles.

```bash
aws cloudformation deploy --stack-name cloudoptics-rt-base --template-file infra/roundtrip/base.yaml --capabilities CAPABILITY_NAMED_IAM --tags cloudoptics:roundtrip=t25 cloudoptics:deployment=base --parameter-overrides AvailabilityZones=$AZS AlertEmail=$ALERT
```

Confirm the AWS Budgets and SNS subscription emails if they arrive. Then **activate the cost
allocation tags.** Open Billing and Cost Management, then Cost allocation tags, and activate the
user-defined tags `cloudoptics:roundtrip` and `cloudoptics:deployment`. A key can take up to 24
hours to appear after the first tagged resource exists, so deploying the base stack early helps. It costs nothing. PR 12b-2 finds
the bill lines by these tags: `cloudoptics:roundtrip=t25` for the run, and
`cloudoptics:deployment` = `asg`, `lambda`, `fargate`, `loadgen` or `base` for the deployment a
line belongs to. Activate the tags before 4 Jan: untagged lines are not counted, and if any judged
day (5–10 Jan) has no tagged compute line for a deployment, or less than its minimum, the judge
says which day rather than judge on part of the bill. For A the whole comparison stops; for B or C
only that pair has no verdict, and the other pair is still judged.

Activation is not retroactive: a tag activated late leaves the earlier usage untagged in the bill. If the comparison stops on a missing day, backfill the cost allocation tags in the Billing console (Cost allocation tags, **Backfill tags**, starting from January), wait for the CUR refresh (Data Exports and CUR refresh once every 24 hours), then reload the month in Cloudoptics and run the judge again. A backfill only changes whether a key is active in past months; usage of a resource from before it carried the tag stays untagged.

**3. Deploy the three deployments with the service role.** Every run stack must be deployed with
`--role-arn`, or the teardown timer can't delete it.

```bash
aws cloudformation deploy --stack-name cloudoptics-rt-asg --template-file infra/roundtrip/asg-alb.yaml --role-arn "$ROLE" --tags cloudoptics:roundtrip=t25 cloudoptics:deployment=asg
aws cloudformation deploy --stack-name cloudoptics-rt-lambda --template-file infra/roundtrip/lambda-alb.yaml --role-arn "$ROLE" --tags cloudoptics:roundtrip=t25 cloudoptics:deployment=lambda
aws cloudformation deploy --stack-name cloudoptics-rt-fargate --template-file infra/roundtrip/fargate-alb.yaml --role-arn "$ROLE" --tags cloudoptics:roundtrip=t25 cloudoptics:deployment=fargate
```

If a stack fails with `AccessDenied`, the event names the missing action. Add it to
`CfnServiceRole` in `base.yaml` and redeploy the base stack (step 2). Then delete the failed stack
and run its deploy again.

**4. Read the ALB host names.**

```bash
host() { aws cloudformation describe-stacks --stack-name "$1" --query "Stacks[0].Outputs[?OutputKey=='AlbHost'].OutputValue" --output text; }
ASG=$(host cloudoptics-rt-asg); LAMBDA=$(host cloudoptics-rt-lambda); FARGATE=$(host cloudoptics-rt-fargate)
```

**4b. Calibrate WorkN** (about 30 minutes; the load is tiny). The run's `WorkN` should make a
request cost about 40 ms of CPU on A. Measure it with a short calibration run of the load
generator, then read the timings.

```bash
CAL=$(date -u -d '+10 min' +%Y-%m-%dT%H:%M:00Z); CAL_END=$(date -u -d '+35 min' +%Y-%m-%dT%H:%M:00Z)
aws cloudformation deploy --stack-name cloudoptics-rt-loadgen --template-file infra/roundtrip/loadgen/loadgen.yaml --role-arn "$ROLE" --tags cloudoptics:roundtrip=t25 cloudoptics:deployment=loadgen --parameter-overrides AsgHost=$ASG LambdaHost=$LAMBDA FargateHost=$FARGATE Seed=calibration RampMin=5 RunStart=$CAL RunEnd=$CAL_END
aws lambda invoke --function-name cloudoptics-rt-target --cli-binary-format raw-in-base64-out --payload '{"path":"/work","queryStringParameters":{"n":"20000"}}' /dev/stdout
```

- The `aws lambda invoke` body shows `cpu_ms`, B's CPU time for one request.
- After the calibration window ends, run `aws logs tail /aws/lambda/cloudoptics-rt-loadgen --since 40m`.
  Take `p50_ms` for `asg` from the minutes after the ramp. At this low load it is A's CPU time
  per request plus a millisecond or two.
- If A's `p50_ms` is between 30 and 50, keep `WorkN=20000`. Otherwise set
  `WorkN = round(20000 × 40 / p50_ms)` and note it. If A is above 50 ms even after that, stop and
  ask: the ceiling in the estimate assumes no more.

**5. Start the load.** Set `RunStart` to a whole minute at least 10 minutes ahead and `WORKN` to
the value from step 4b. Write both down. Every parameter is passed again, so nothing is left from
the calibration run.

```bash
WORKN=20000
aws cloudformation deploy --stack-name cloudoptics-rt-loadgen --template-file infra/roundtrip/loadgen/loadgen.yaml --role-arn "$ROLE" --tags cloudoptics:roundtrip=t25 cloudoptics:deployment=loadgen --parameter-overrides AsgHost=$ASG LambdaHost=$LAMBDA FargateHost=$FARGATE Seed=t25-2027-01 RampMin=30 WorkN=$WORKN RunStart=2027-01-04T12:00:00Z RunEnd=2027-01-11T08:00:00Z
```

**5b. Check that every run stack uses the service role.** The teardown timer only works for a
stack that CloudFormation can delete with `cloudoptics-rt-cfn`. Each line must print `$ROLE`:

```bash
for s in asg lambda fargate loadgen; do echo "$s $(aws cloudformation describe-stacks --stack-name cloudoptics-rt-$s --query "Stacks[0].RoleARN" --output text)"; done
```

If a line prints `None`, delete that stack and deploy it again with `--role-arn "$ROLE"`.

**6. Check the first 40 minutes, and record the run.**
- Run `aws logs tail /aws/lambda/cloudoptics-rt-loadgen --since 10m`. The first line's
  `"scheduled"` must be a real time such as `2027-01-04T12:00:00Z`, not the literal
  `<aws.scheduler.scheduled-time>`; that shows Scheduler filled it in. Each line should show
  `err: 0` and `unsent: 0` for all three deployments, with `planned` rising during the warm-up.
- Run `aws elbv2 describe-target-health --target-group-arn <arn>` for `cloudoptics-rt-asg` and
  `cloudoptics-rt-fargate`. Each should show two healthy targets.
- Record the Region, AZs, `RunStart`, `RunEnd`, `Seed`, the other loadgen parameters and the commit
  SHA in `cloudoptics-reports/costmap-s5b-sdd/progress.md` under "T25 run". PR 12b-2 needs them.
- **To stop early,** delete the loadgen stack, which stops the load at once:
  `aws cloudformation delete-stack --stack-name cloudoptics-rt-loadgen --role-arn "$ROLE"`.
  To stop the spend too, delete the other run stacks the same way.

**7. Mon 11 Jan: check the teardown, then delete the base stack.** The run stacks delete
themselves from 09:00 UTC. The load generator's network interfaces can take about 20 minutes to
release.

```bash
for s in loadgen asg lambda fargate; do aws cloudformation describe-stacks --stack-name cloudoptics-rt-$s --query "Stacks[0].StackStatus" --output text 2>&1 | tail -1; done
for s in loadgen asg lambda fargate; do aws cloudformation wait stack-delete-complete --stack-name cloudoptics-rt-$s; done
aws cloudformation delete-stack --stack-name cloudoptics-rt-base
aws cloudformation wait stack-delete-complete --stack-name cloudoptics-rt-base
aws resourcegroupstaggingapi get-resources --tag-filters Key=cloudoptics:roundtrip,Values=t25 --query "ResourceTagMappingList[].ResourceARN"
```

Each run stack should report that it does not exist. If one shows `DELETE_FAILED`, run
`aws cloudformation delete-stack --stack-name <name> --role-arn "$ROLE"` again. The last command
should print an empty list once the base stack is gone (the tagging API can list a deleted
resource for a short while; check again later before deleting anything by hand).

**8. After the bills settle** (about 13–15 Jan, plus a CUR lag of 24–48 hours), run PR 12b-2's
`roundtrip_judge.py --connection <staging connection id> --from 2027-01-04 --to 2027-01-11` and
record the result. It exits 0 when at least one pair was judged and 2 when none was (each
reason is printed); a 2 means no row was written, so read the reasons before running it again.

**If the run moves.** Redeploy the base stack with a new `TeardownAt`, and pass new `RunStart` and
`RunEnd` values to the loadgen stack.

## Sources (read 20 Dec 2026)

| Fact | Source | Quote (≤ 25 words) |
|---|---|---|
| Teardown works without `iam:PassRole` | [CloudFormation service role](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/using-iam-servicerole.html) | "Other users that have permissions to perform operations on this stack are able to use this role, regardless of whether those users have the `iam:PassRole` permission" |
| Nothing retained without `DeletionPolicy` | [DeletionPolicy attribute](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-deletionpolicy.html) | "If a resource has no `DeletionPolicy` attribute, CloudFormation deletes the resource by default." (RDS is the exception; these templates have none.) |
| Scheduler calls DeleteStack directly | [Universal targets](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-targets-universal.html) | "in the following format: `arn:aws:scheduler:::aws-sdk:{{service}}:{{apiAction}}`" (read-only prefixes such as get, describe and list are unsupported; delete is not one of them) |
| The load stops at the end date | [Schedule types](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html) | "A rate-based schedule starts after the start date you specify for your schedule, and runs at a regular rate that you define until the schedule's end date." |
| The minute comes from the schedule, not the clock | [Context attributes](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-context-attributes.html) | "`<aws.scheduler.scheduled-time>` – The time you specified for the schedule to invoke its target" |
| Schedules can't be tagged | [AWS::Scheduler::Schedule](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-scheduler-schedule.html) | The property list has no `Tags` (and no `ActionAfterCompletion`), so the one-time schedules stay until the base stack is deleted. |
| Scheduler free tier | [EventBridge pricing](https://aws.amazon.com/eventbridge/pricing/) | "You can make 14,000,000 invocations per month for free." |
| ALB Lambda target contract | [Lambda functions as targets](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/lambda-functions.html) | "The response from your Lambda function must include the Base64 encoding status, status code, and headers. You can omit the body." |
| T4g bills surplus credits by default | [Unlimited mode concepts](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-unlimited-mode-concepts.html) | "T9g, T8i, T4g, T3a, and T3 instances never receive launch credits because they launch in Unlimited mode by default" |
| Load generator's only policy | [Lambda in a VPC](https://docs.aws.amazon.com/lambda/latest/dg/configuration-vpc.html) | "attaching the AWS managed policy AWSLambdaVPCAccessExecutionRole to your function's execution role." |
| Fargate needs a route out for the image | [Fargate task networking](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-networking.html) | "For a task on Fargate to pull a container image, the task must have a route to the internet." |
| Fargate ARM64 zone exception | [ARM64 on ECS](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-arm64.html) | Linux, platform 1.4.0 or later; the `use1-az3` zone is not supported. |
| Amazon Linux 2023 image and Python | [AL2023 on EC2](https://docs.aws.amazon.com/linux/al2023/ug/ec2.html), [Python in AL2023](https://docs.aws.amazon.com/linux/al2023/ug/python.html) | Parameter `/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64`. "AL2023 makes Python 3 available as `/usr/bin/python3`" (3.9; `service.py` stays 3.9-compatible) |
| Cost allocation tag activation | [Activating tags](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/activating-tags.html) | "it can take up to 24 hours for the tag keys to appear on your cost allocation tags page for activation." |
| Cost allocation tag backfill | [Backfill cost allocation tags](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/cost-allocation-backfill.html) (read 22 Dec 2026) | "With a backfill, you apply each tag key's current activation status to past months." "Backfill will update your Cost Explorer, Data Exports, and AWS Cost and Usage Report automatically. Because these services refresh your data once every 24 hours, your backfill won't update as soon as it succeeds." |
| Budgets are free without actions | [Budgets pricing](https://aws.amazon.com/aws-cost-management/aws-budgets/pricing/) | "You can monitor and receive notifications on your budgets free of charge." |
| Budget counts credits unless told not to | [Budget CostTypes](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-properties-budgets-budget-costtypes.html) | "Specifies whether a budget includes credits. The default value is `true`." (refunds: the same) |
| Failed deletes are reported | [CloudFormation events in EventBridge](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/eventbridge-integration.html), [Stack Status Change detail](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/event-detail-stack-status-change.html) | "These events are guaranteed to be delivered, and they might be delivered out of order." Detail type `CloudFormation Stack Status Change`, field `status-details.status`. |
| Budgets refresh | [Managing costs with Budgets](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html) | "AWS Budgets information is updated up to three times a day." |
| Public IPv4 price | [VPC pricing](https://aws.amazon.com/vpc/pricing/) | "Hourly charge for In-use Public IPv4 Address $0.005" |
| Rates in the estimate | AWS Price List files (`AWSELB`, `AmazonECS`, `AWSLambda` published 10 Dec 2026; EC2 on-demand feed 19 Dec 2026) | ALB $0.0225/$0.02646 per hour and $0.008/$0.0084 per LCU-hour; t4g.small $0.0168/$0.0188; Fargate ARM $0.03238/$0.03725 per vCPU-hour and $0.00356/$0.00409 per GB-hour; Lambda arm64 $0.0000133334 per GB-s and $0.20 per 1M requests (us-east-1/eu-west-2) |

## Standards applied

| Standard | Where this follows it |
|---|---|
| [Well-Architected COST04-BP04](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_decomissioning_resources_decomm_automated.html): "Use automation to reduce or remove the associated costs of the decommissioning process." | The teardown timer (guard 3) |
| [Well-Architected COST03-BP02](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_monitor_usage_org_information.html): a tagging schema for cost allocation | `cloudoptics:roundtrip=t25` on every taggable resource, plus stack tags (a test checks this against cfn-lint's resource schemas) |
| [Well-Architected REL07-BP04](https://docs.aws.amazon.com/wellarchitected/latest/reliability-pillar/rel_adapt_to_changes_load_tested_adapt.html): "Adopt a load testing methodology to measure if scaling activity meets workload requirements." | A seeded, recorded load. Its spikes scale C out (target tracking at 50%); A, at about 35% CPU in a spike, normally stays at its minimum, which the README states rather than hides |
| [Performance Testing on AWS, test types](https://docs.aws.amazon.com/solutions/latest/performance-testing/understanding-test-types.html) and [realistic scenarios](https://docs.aws.amazon.com/solutions/latest/performance-testing/designing-realistic-test-scenarios.html): "Include a ramp-up period and exclude warm-up data from analysis." | A 30-minute ramp, then 7 days of steady daily shape (well past the 15-minute minimum). Parameters are recorded in step 6. |
| [CloudFormation best practices](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/best-practices.html): "To separate permissions between a user and the CloudFormation service, use a service role." | `cloudoptics-rt-cfn`. It can't create or change IAM: every role is in the base stack, deployed by the owner. |
| Least privilege | The load generator has only `AWSLambdaVPCAccessExecutionRole`. Its schedule role can only invoke that one function, and the teardown role can only delete the four run stacks. The service role allows exactly the permissions the CloudFormation resource handlers list for the resource types used, minus features not used (a test keeps them in step), with no `service:*` actions. Its actions are checked against the Service Authorization Reference by cfn-lint W3037. `ec2:RunInstances` is limited to t4g.small/medium. Each role can be passed only to its own service. Lambda, logs and schedules are scoped to `cloudoptics-rt-*` names. **Remaining deviation:** the handlers' own read-only `ec2:Describe*`, `ec2:Get*`, `autoscaling:Describe*` and `elasticloadbalancing:Describe*`, and actions without resource-level permissions, are on `*` (`trivy:ignore:AVD-AWS-0057`). |
