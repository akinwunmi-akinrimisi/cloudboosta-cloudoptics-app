# ADR-039: Early spike warning from AWS usage metrics

Status: Proposed 1 Jan 2027. Built and switched off (`Settings.spike_warning`).

PRD v2 ALR (docs/15_prd_v2.md, "ALR — Early spike warning and channels (stage 4b)", AC1, AC2,
AC4, AC5 and the email part of AC3) and stage bullet 4b-1. Slack, Microsoft Teams and WhatsApp
(the rest of AC3) are the separate package 4b-CHAN (§8).

## Context

Anomalies (PRD US-5, `anomalies/`) are read from the bill, and the bill arrives a day or more
after the usage: AWS "updates your Cost and Usage Report at least once a day until your charges
are finalized", and Data Exports refreshes "each time the source data is updated. For CUR 2.0,
this occurs at least once a day" (Sources). A runaway model loop or a NAT gateway copying a
bucket can cost hundreds of dollars before the bill shows it. AWS publishes usage as CloudWatch
metrics within minutes, so an estimate from usage can warn within the hour.

Three things make this harder than it looks: the newest hour's metrics are incomplete; a missing
price must never look like a free hour; and an alert that fires for cents, at 3 a.m., or ten
times a day is turned off and then misses the real one (Google SRE book, "Monitoring Distributed
Systems": page only for what is urgent, actionable and user-visible).

## Decision

### 1. The switch, the plan and the workspace's setting

`Settings.spike_warning` (env `CLOUDOPTICS_SPIKE_WARNING`), off by default. No deployment spec
sets it (`test_spike_warning.py` reads both App Platform specs); each environment turns it on by
itself through a GitHub variable, as every switch (docs/11g RB-18): `SPIKE_WARNING` for staging,
`PRODUCTION_SPIKE_WARNING` for production, in `provision.py` `RUNTIME_SWITCHES` and both setup
workflows' switch checks. Off, the hourly poll queues nothing, a queued check reads nothing,
and the routes answer 404.

On, each workspace is still off until an admin turns it on (`spike_setting.enabled`, default
false). With billing on, it needs the plan feature `spike_warning` (Growth and Scale,
`billing/catalogue.py`; design partners have every feature): turning it on otherwise is 403
`plan_limit`, and the job checks again at every run, so a downgrade stops the reads at the next
hour.

The customer's role needs nothing new. `cloudwatch:GetMetricData` and `cloudwatch:ListMetrics`
have been in the resource role since the first access template and are in
`ROLE_OPERATIONS["resource"]`; no template version, nothing for the founder to publish. A role
that is denied them anyway (an organization policy) gives "couldn't check" with its own reason
(`no_permission`), never a quiet hour.

### 2. What is read (AC1), and what it costs

The job `spikes.check` runs per workspace (queue `analysis`; queueing lock and run lock
`spikes:<workspace>`, the job deadline 10 minutes, two retries), queued by `spikes.poll` at 25
minutes past each hour for every workspace that turned the warning on and has an AWS connection
whose admin accepted the CloudWatch charge (`cloud_connection.cw_accepted_at`, the
deployment-advice opt-in, ADR-024 §9). The poll reads `spike_setting.enabled` across workspaces
through a read-only `scheduler_read` policy, as the map's build sweep reads `map_setting`.

Per connection, per account with the read-only resource role, only the Regions and services in
use: the last 14 days of the bill (`cost_daily`: Bedrock or token usage types, `BoxUsage`,
`NatGateway-Bytes`) and the inventory's running On-Demand EC2 instances. In each:

| Source | ListMetrics (`RecentlyActive=PT3H`) | GetMetricData, hourly | Why this metric |
|---|---|---|---|
| AI model APIs | `AWS/Bedrock` `InputTokenCount`, `OutputTokenCount` | `Sum` per `ModelId` alone | Tokens are what Bedrock on-demand inference is priced by; the `ModelId` + `ContextWindow` subset counts the same tokens again and is not read |
| Compute | `AWS/Usage` `ResourceCount`, `Service=EC2, Type=Resource, Resource=vCPU` | `Average` per `Class` ending `/OnDemand` | The running On-Demand vCPUs of a class, the figure EC2's vCPU quotas use; one metric per class instead of one per instance |
| Data transfer | `AWS/NATGateway` `BytesInFromSource`, `BytesInFromDestination` | `Sum` per `NatGatewayId` (a Regional NAT gateway's per-zone series when it has no total) | The bytes a NAT gateway processes, billed per GB |

Reads go only through `cw_reader.run_calls`: each call is reserved first against the
connection's accepted monthly limit (`map_cw_budget`) and the workspace's daily budget
(`metrics_daily_budget`); a refusal reads nothing more. A new month's limit is the profile job's
rule (last month's accepted cap); with no limit row the check is "couldn't check"
(`no_read_limit`), never a made-up limit. A month used up pauses the month, as for the profile.
The limit is shared with deployment advice: the settings route shows each connection's metrics
per run and per month next to the limit, and an admin raises the limit on the map page (up to ten
times the profile's monthly metrics) or waits for the month.

One GetMetricData call reads four weeks of hours (the baseline, §4) and the hours to judge, at
`Period=3600`, packed by `plan.pack` (at most 500 metrics and 100,800 points a call). AWS charges
per metric requested, not per point: "USD 0.01 per 1,000 metrics requested" (Price List
AmazonCloudWatch, `CW:GMD-Metrics`, us-east-1). So one metric read every hour costs
744 × USD 0.00001 = **USD 0.0074 a month** (a 31-day month), in the customer's account:

| Workspace | Metrics an hour | Metrics a month | CloudWatch a month |
|---|---|---|---|
| One model, one NAT gateway, one vCPU class, one Region | 5 | 3,720 | USD 0.04 |
| Three models, two NAT gateways, two classes, two Regions | 24 | 17,856 | USD 0.18 |
| Ten models, six NAT gateways, four classes, three Regions | 108 | 80,352 | USD 0.80 |

ListMetrics is an ordinary API request (`CW:Requests`, USD 0.01 per 1,000 after the account's
first 1,000,000 a month): five calls per account and Region an hour, 3,720 a month, at most
USD 0.04 a Region if the free requests are used up elsewhere.

### 3. Complete hours only

An hour `[h, h+1)` is judged once 20 minutes have passed since it ended
(`detect.DELAY`): new data can take "up to 2 minutes" before statistics are retrievable and a new
metric "up to 15 minutes" to appear in ListMetrics (Sources). The poll runs at :25, so each run
judges the hour before. GetMetricData answers the hour in progress with the points it has so far
(and EndTime is exclusive); that partial hour is never judged, and the test reads it from a fake
that does answer it. A run judges every complete hour since the last one it judged, at most six
(a worker that was down catches up); the first run judges only the newest. The hours judged and
the newest hour recorded commit in one transaction, so a retry never counts an hour twice.

### 4. The estimate, usual, and a spike (AC2)

**Estimate** = usage × the stored Price List price (`aws_price_rate`, read through
`price_source.load_rate_card`; a missing ref is fetched once from our own account, with the
Price List cooldown):

- Bedrock: a reviewed table from model id to the Price List's model (`spikes/models.py`;
  Claude Sonnet 4.6 and Haiku 4.5 in `AmazonBedrockFoundationModels`, Nova Lite and Pro in
  `AmazonBedrock`); a global inference profile (`global.`) at the global price, a geographic one
  (`us.`, `eu.`...) or a Region's at the Regional price.
- NAT: bytes / GiB × the `NatGateway-Bytes` rate.
- Compute: vCPU-hours × the class's price per vCPU-hour, from the account's own running
  instances of that class in the Region (their Linux On-Demand rates over their vCPUs).

A model not in the table, an application inference profile, a price AWS doesn't list, a class
with no instance seen, or a non-Linux instance: that line is "couldn't estimate" with its reason
(`spike_check.gaps`, shown by the settings route), never USD 0. Each line is judged on its own,
so no sum mixes a priced line with an unpriced one. Prices are public list prices before any
discount, in US dollars.

**Usual** is the higher of two medians of the line's own estimates: the same hour of the day
over the 14 days before, and the same hour of the week over the 4 weeks before. A median ignores
one odd hour (a past spike doesn't raise usual); the hour of the day follows a working day's
shape; the hour of the week keeps a weekly batch (every Sunday at 03:00) from warning every week.
Taking the higher of the two warns less, never more. An hour with no point counts as no use:
these metrics are published when there is something to count, as CloudWatch's own alarms assume
(`notBreaching`, Sources). We chose medians over a mean and standard deviation because a week of
hourly costs is neither normal nor stable, and over a model because it must be explainable in one
sentence ("about USD 26.40 in that hour, against about USD 0.66 usual").

**A spike** needs both: the hour at least `ratio` times usual (default 2.00, allowed 1.2 to 20)
and at least `floor_usd` above usual (default USD 5.00, allowed 1 to 100,000). The ratio alone
pages about cents; the floor alone about a large workload's ordinary hours. New use (usual 0) is
a spike once it passes the floor.

**An episode** is one line's run of spikes: it opens with the first spike hour and ends after
three complete hours in a row that are not spikes (`END_HOURS`; `ended_at` is the end of the
third). One email per episode; a spike after it ended is a new episode. At most one episode is
open per line (a partial unique index).

**Billed next to the estimate.** Every figure stays an estimate. Once AWS's bill for that day is
in (the connection has a newer bill day; the newest is still filling), the warnings route shows
the day's billed amount for that source, account and Region next to it (`billed`), named as
covering the whole source that day.

### 5. Email, once per episode (AC3, email)

Recipients are the anomaly alerts': members (admin and member roles) whose `anomalyAlert`
preference is on, plus the workspace's extra anomaly addresses (`alert_setting`). Delivery is the
email-once outbox (`notifications/once.py`): one claim of the message's lines (`spike:<episode>`
and its day slot, §6), Postmark called with no connection held, then the outcome recorded. An
unclear outcome stays `sending` and is never sent again; a refusal is `failed` and goes into the
next message. With no recipient the episode lines are `skipped`. An episode not told within 48
hours (a long outage) is not told.

### 6. Quiet hours and the daily cap (AC5)

Defaults, per workspace: quiet hours 22:00 to 07:00, at most 3 messages a day. Both are in the
workspace's IANA time zone (`tenant.time_zone`, default Africa/Lagos). During quiet hours nothing
is sent; every episode begun meanwhile goes in one summary at the first run after they end. The
cap counts messages by the local date through day slots (`spike-msg:<local date>:<n>`, claimed
with the episode lines, so two runs cannot both use slot 3); once the day's slots are used,
further episodes wait and go in the next allowed message. A start equal to the end means no
quiet hours.

Time zones and DST: the job converts the UTC instant with `zoneinfo`, which applies the zone's
offset for that instant (Python docs, Sources). So the quiet night keeps its local times across a
change and is an hour shorter or longer that night; both 01:30s of an autumn night are quiet; the
cap's day is the local date. The email names each hour in local time, and an hour across a change
with both abbreviations ("01:00 EDT to 01:00 EST"). Tests cover New York's spring and autumn
changes of 2027.

### 7. The words (AC4)

`spikes/words.py`, in the house style of `costmap/report/copy.py`: "Each amount is our estimate,
from the usage AWS reports each hour and AWS's public list prices before any discount. It is not
a charge." and "AWS's bill for these hours comes later: AWS updates its cost and usage data at
least once a day, so a day's charges can take a day or more to show." No banned word, no "CUR",
no metric names. Every couldn't-check reason has a sentence (`words.REASON`).

### 8. One rendered alert, several senders

`spikes/alert.py` builds an `Alert` with no channel in it (items, zone, link); `email()` renders
it. 4b-CHAN adds a sender per channel that renders the same `Alert` and claims its own lines; the
detector, episodes, quiet hours and cap do not change.

### 9. Settings and data

`GET/PUT /v1/tenants/{t}/spike-warnings/settings` (any member reads; an admin changes, audited
`spike_settings.updated`) and `GET /v1/tenants/{t}/spike-warnings` (the last 14 days). No web
screen: the web bundle is at 298.9 of its 300 KB budget, which is not raised; the API ships
alone.

Migration 0099: `spike_setting` (workspace-wide), `spike_episode` and `spike_check` (per
connection, ON DELETE CASCADE), all RLS ENABLE + FORCE with the tenant policy, in the deletion
job's tables. Episodes hold AWS ids (account, Region, model id, NAT gateway id), amounts and
hours; no personal data. Logs carry ids and error types only.

## Consequences

- An admin hears about a Bedrock, EC2 or NAT gateway cost jump about half an hour after the hour
  ends, with a figure, instead of a day or more later from the bill.
- It costs the customer cents a month in CloudWatch, always within the limit they accepted; the
  spike reads can use up that limit before deployment advice's daily reads, which then wait for a
  raised limit or the next month.
- The warning depends on the deployment-advice CloudWatch opt-in; a workspace without it sees
  "couldn't check" (`cloudwatch_not_accepted`).
- The model table must be kept current: a new model is "couldn't estimate" until it is added.

## Left out

- Slack, Microsoft Teams and WhatsApp (4b-CHAN).
- Bedrock invocations, cache-read and cache-write tokens, image and video models, provisioned
  throughput, batch inference; models other than the four in the table.
- EC2 `NetworkOut` and load balancer bytes: their billable share depends on the destination,
  which a metric doesn't say; NAT gateway processing is the transfer cost a metric prices exactly.
- Spot and Savings Plans pricing (list On-Demand only), Windows and licensed instances.
- The reader's own currency (USD only for now), and a web screen (JS budget).
- Google Cloud, Azure and DigitalOcean (PRD Phase 7).

## Sources (all read 1 Jan 2027)

- Amazon Bedrock User Guide, "Monitor Amazon Bedrock with Amazon CloudWatch" (runtime metrics:
  `InputTokenCount`, `OutputTokenCount`, `Invocations`, dimension `ModelId`).
- Amazon Bedrock model cards (Claude Sonnet 4.6, Claude Haiku 4.5, Nova Lite, Nova Pro) and
  "Supported Regions and models for inference profiles".
- Amazon EC2 User Guide, "CloudWatch metrics for Amazon EC2", usage metrics (`AWS/Usage`
  `ResourceCount`, dimensions Service, Type, Resource, Class; the Standard class families).
- Amazon VPC User Guide, "CloudWatch metrics for your NAT gateway" (`BytesInFromSource`,
  `BytesInFromDestination`, `NatGatewayId`; Regional NAT gateways add `AvailabilityZone`).
- Amazon CloudWatch API Reference, `GetMetricData` (500 metrics and 100,800 points a call,
  hourly data kept 455 days, EndTime exclusive, StatusCode values, charged per metric) and
  `ListMetrics` (`RecentlyActive` `PT3H`, up to 15 minutes to appear, 500 a page, NextToken).
- Amazon CloudWatch API Reference, `PutMetricData` (late data points), and the CloudWatch User
  Guide, "Publish custom metrics" (up to 2 minutes before statistics can be retrieved).
- Amazon CloudWatch User Guide, "Configuring how CloudWatch alarms treat missing data".
- Amazon CloudWatch pricing page, and the AWS Price List files AmazonCloudWatch
  20261217171758 (`CW:GMD-Metrics` USD 0.01 per 1,000 metrics; `CW:Requests` USD 0.01 per
  1,000 after 1,000,000 free), AmazonBedrock 20261229164034 and AmazonBedrockFoundationModels
  20261222182239 (us-east-1).
- AWS Cost and Usage Report User Guide, "Understanding your report versions"; AWS Data Exports
  User Guide, "Understanding export delivery".
- Python documentation, `zoneinfo` (fold, conversion from UTC, the tzdata package on Windows).
- Google SRE book, "Monitoring Distributed Systems" (actionable pages, alert fatigue).
- AWS Well-Architected Framework, Cost Optimization Pillar: COST01-BP06 "Monitor cost
  proactively", COST02-BP05 "Implement cost controls" (notifications when usage is outside
  policy), COST03-BP05 "Configure billing and cost management tools" (notifications when cost or
  usage passes defined limits).
