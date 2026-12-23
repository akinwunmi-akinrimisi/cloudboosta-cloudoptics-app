# Scaling read fixtures (cost map S5b.1, ADR-024 §1.2)

One file per map-role scaling read, in the JSON form boto3 returns, with the fields and nesting
of the documented response. `tests/test_costmap_scaling.py` serves them through real boto3
clients and the allow-list guard of `tests/costmap_stub.py`; botocore validates the request
parameters against the service model. Values are made up (account 111122223333, `*EXAMPLE`
ids).

Each file also carries documented fields that `costmap/scaling.py` `ALLOWED_FIELDS` leaves
out (names, ARNs, tags, alarms, free text), with values containing `MARKER`, so a test fails
when one of them reaches `map_scaling_config`. The Auto Scaling group's tags include a
`UserData` tag holding a fake script: the response has no user data field, and the tag must not
be stored either.

API Reference pages, all read 20 Dec 2026:

| File | Operation | API Reference |
|---|---|---|
| `autoscaling_describe_auto_scaling_groups.json` | `DescribeAutoScalingGroups` | [AutoScalingGroup](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_AutoScalingGroup.html) |
| `autoscaling_describe_policies.json` | `DescribePolicies` | [ScalingPolicy](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_ScalingPolicy.html) |
| `autoscaling_describe_scheduled_actions.json` | `DescribeScheduledActions` | [ScheduledUpdateGroupAction](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_ScheduledUpdateGroupAction.html) |
| `autoscaling_describe_warm_pool.json` | `DescribeWarmPool` | [DescribeWarmPool](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_DescribeWarmPool.html) |
| `autoscaling_describe_scaling_activities.json` | `DescribeScalingActivities` | [Activity](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_Activity.html) |
| `application_autoscaling_describe_scalable_targets.json` | `DescribeScalableTargets` | [ScalableTarget](https://docs.aws.amazon.com/autoscaling/application/APIReference/API_ScalableTarget.html) |
| `application_autoscaling_describe_scaling_policies.json` | `DescribeScalingPolicies` | [ScalingPolicy](https://docs.aws.amazon.com/autoscaling/application/APIReference/API_ScalingPolicy.html) |
| `application_autoscaling_describe_scheduled_actions.json` | `DescribeScheduledActions` | [ScheduledAction](https://docs.aws.amazon.com/autoscaling/application/APIReference/API_ScheduledAction.html) |
| `application_autoscaling_get_predictive_scaling_forecast.json` | `GetPredictiveScalingForecast` | [GetPredictiveScalingForecast](https://docs.aws.amazon.com/autoscaling/application/APIReference/API_GetPredictiveScalingForecast.html) |
| `lambda_get_function_scaling_config.json` | `GetFunctionScalingConfig` | [GetFunctionScalingConfig](https://docs.aws.amazon.com/lambda/latest/api/API_GetFunctionScalingConfig.html) |
