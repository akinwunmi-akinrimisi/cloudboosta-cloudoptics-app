# ADR-031: More savings rules from the bill (PRD v2 4c-RULES)

- Status: Proposed (25 Dec 2026). A planning draft of this ADR was pushed first so the cost
  map moves work (branch `costmap-moves-m1-m12`) could check it for overlap. Revised the same
  day after the PR #224 review (see "Review of PR #224"), and again after its second round
  (see "Review of PR #224, round 2").
- PRD: docs/15_prd_v2.md §4c "8 to 10 more savings rules (S3, NAT and data transfer, Lambda,
  deeper RDS)". Exit gate: "New rules each tested against real or recorded bills".
- Code: `apps/api/src/cloudoptics/analysis/storage.py` (R14, R3b),
  `apps/api/src/cloudoptics/analysis/billing.py` (R15 and the bill loader).
  Tests: `apps/api/tests/test_bill_rules_4c.py`.

## Context

The 1b rules (R1 to R8, R6b, R10) cover EC2, EBS, Elastic IPs, load balancers, RDS instances,
Extended Support and idle NAT gateways. The PRD asks for S3, NAT and data transfer, Lambda and
deeper RDS. The cost map moves (ADR-023 §6 M1 to M12, ADR-024 §5 to §6 M13 to M36) already
cover several of the obvious ideas, and a rule must never repeat a move.

## Split with the cost map moves

A rule here uses only what the CUR 2.0 bill shows: line item usage types, usage amounts and
costs per resource (`cost_resource_daily`). No map graph, no customer answers, no CloudWatch
metrics. Everything that needs one of those is a move.

Not built as rules, because they are moves:

| Idea | Move | Why it is a move |
|---|---|---|
| S3/DynamoDB gateway endpoint instead of NAT | M1 | Needs route tables and endpoints from the map graph; the S3 share of NAT bytes is not on the bill |
| gp2 to gp3 (EBS) | M2, and rule R3 | Already a rule (R3) and a move |
| Graviton for RDS / ElastiCache | M4 | Needs a rebuild decision and answers |
| Lambda on arm64 | M5 | Needs a rebuild decision and answers |
| One NAT gateway instead of one per AZ / a NAT per AZ | M7, M11 | Needs the map graph and the down-time answer |
| Multi-AZ for a live production database | M12 | Needs the live and down-time answers |
| Lambda provisioned concurrency right-size or schedule | M21 (built) | Needs metrics and answers; see "Check with moves" below |
| Aurora Standard ↔ I/O-Optimized | M23 (built) | Bill-based move already in `costmap/deploy/tune.py` |
| S3 internet egress → CloudFront | M32 (built) | Re-platform move already in `costmap/deploy/replatform.py` |

## Decision

Four rules are built. Each reads only the usage types named, fails closed when the bill does
not support the conclusion, prices the saving at the tenant's own rates from the bill
(`basis = effective_rate`) and must save at least `MIN_SAVING_USD` (USD 1.00) a month. "A
month" is the 30 days up to the newest bill day (`billing.WINDOW_DAYS`, as R6b and R10).
Usage types are compared without their Region code (`EU-`, `USE1-`, `AFS1-`; none for some
us-east-1 types), per the AWS Region billing codes page.

Money is never rounded in a rule: savings, costs and dollar evidence leave the rule
unrounded (Python floats from the bill's own amounts); the store rounds `cost_now` and
`cost_after` once, and the page formats every amount (unit prices to 6 decimal places).

What a resource has now (GB, objects, IOPS, the value a rollback puts back) is read from the
newest complete bill day, the day before the newest (`billing.complete_day`). CUR 2.0 is
refreshed "at least once a day" while the billing period is open (Data Exports, export
delivery), so the newest day is still filling: a quantity read from it can be a fraction of
the real one (`costmap/costs.py` `cost_period` says the same). Sums over the window (fees,
costs) keep the newest day: it is what was billed. With nothing billed on the complete day,
the rule recommends nothing.

### R14_s3_ia_reads: S3 data read or deleted too often for its infrequent-access class

- Detects: a bucket in S3 Standard-IA, One Zone-IA or Glacier Instant Retrieval whose
  retrieval and early-delete fees make it cost more than S3 Standard would.
- Reads (service `AmazonS3`, per bucket = `line_item_resource_id`):
  `TimedStorage-{SIA,ZIA,GIR}-ByteHrs`, `TimedStorage-{SIA,ZIA,GIR}-SmObjects`,
  `Retrieval-{SIA,ZIA,GIR}`, `EarlyDelete-{SIA,ZIA,GIR}[-SmObjects]`, and every bucket's
  `TimedStorage-ByteHrs` for the account and Region's own S3 Standard rate.
- Formula, per class of the bucket: now = class storage + its retrieval + its early-delete
  fees; after = the class's GB-months × the account and Region's S3 Standard rate (Σ cost /
  Σ GB-months of Standard storage). A class is flagged only on its own figures; the
  recommendation covers the flagged classes only (saving = Σ now − after over them), and only
  their objects are copied. A bucket with read-heavy Standard-IA and rarely read Glacier
  Instant Retrieval data moves the Standard-IA objects and leaves the Glacier ones (tested).
- Why it holds (S3 storage classes page): Standard has no minimum storage duration, no
  minimum billable object size and no retrieval fee; the infrequent-access classes have a
  30-day (90 for Glacier IR) minimum, a 128 KB minimum and per-GB retrieval fees.
- Conservative assumptions: the small-object GB-months (objects under 128 KB billed as
  128 KB) are priced in Standard, though Standard bills their real size; the classes' higher
  request prices are not counted; the Standard rate is the average over tiers, never below
  the marginal tier rate.
- Reads must be a habit, not one export or one backfill: a class is flagged only with
  retrieval or early-delete fees on at least `MIN_FEE_DAYS` (4) distinct days, in at least
  `MIN_FEE_WEEKS` (3) of the window's four weeks (days 1-7, 8-14, 15-21, 22-30), and only if
  its saving is still ≥ USD 1.00 without its costliest fee day. A yearly export that reads
  12,000 GB on one day is not a monthly cost (tested: reviewer scenario S2), nor is a backfill
  over six days in a row or a burst over four (tested: round 2, probes P2b and P2c).
- The weeks move with the window (decided, review round 3, N2): they are counted from the
  window's first day, which moves forward one day with each new bill day. A burst of nine or
  more days in a row can therefore fall in three weeks on some days and in two on others
  (days 14-22 of the window span weeks 2, 3 and 4: probe Q8), so the same burst can be found
  one day and not the next. Kept, because fixed calendar weeks would only move the edge (a
  burst across two calendar week boundaries passes the same way) and a burst that long is
  read on most days of the window's third of a month; the saving must still hold without the
  costliest day and pay back the move within six months, so what passes is a real, if
  uneven, monthly cost. A row found on one day and not the next expires (it is not
  verified: the bill check needs the data in S3 Standard) and is reopened when found again.
- One-off cost of moving the objects already there, an upper bound per flagged class, from
  the GB of the newest complete bill day: each GB read once (`RETRIEVAL_USD_GB`: 0.01 for Standard-IA and One
  Zone-IA, 0.03 for Glacier IR, the highest in any Region); the whole minimum storage
  duration at the class's own rate (`MIN_DURATION_MONTHS`: 1, 1 and 3; overwriting an object
  sooner "will incur ... a pro-rated charge for the remainder", storage classes page); per
  object a COPY request (`COPY_REQUEST_USD` 0.000007, sa-east-1, the highest Tier 1 price) and
  a Batch Operations object (0.000001), with at most GB × 8,192 objects (these classes bill
  an object under 128 KB as 128 KB, and 1 GiB / 128 KiB = 8,192); plus one Batch Operations
  job (0.25). Every one of these prices is checked against the Price List fixture of all 37
  Regions (`test_the_price_list_backs_each_formula`). The Batch Operations manifest fee
  (0.000000015 per object listed in the bucket, all classes) is not counted: the bill does not
  give the bucket's object count; it is USD 0.015 a million objects.
- Payback: recommended only when one-off ÷ monthly saving ≤ `MAX_PAYBACK_MONTHS` (6, the
  threshold the review suggested): the move must pay for itself well inside a year, even with
  every one-off price at its upper bound. A bucket read every day pays back in under three
  months (tested at 2.6); one whose reads only just cover its storage does not. Evidence shows `oneOffUsd` and
  `paybackMonths`; note `one_off_copy_cost`.
- Fails closed: no Standard storage in that account and Region (the move cannot be priced);
  class storage no longer billed in the last `STILL_BILLED_DAYS` days. Intelligent-Tiering is
  never read here: it already moves read objects back to Frequent Access with no retrieval
  fee (AWS already applies it).
- Confidence: from the fewest fee days of a flagged class (high ≥ 28, medium ≥ 14, else
  low), not from the days the storage was billed.
- Partial month: a bucket billed on fewer days than the window is not scaled up; the saving
  is what those days cost (it under-states a month), at the lower confidence, and the
  payback test uses that lower saving.
- Risk: the environment factor only (no data is lost; the class can be changed back).
- Versioning: neither the bill nor the scan records bucket versioning. Copying in place in a
  versioned bucket keeps every old copy as a noncurrent version, billed in its old class, so
  the saving would not come. The fix therefore starts with `aws s3api get-bucket-versioning`
  and stops if its Status is Enabled or Suspended ("this fix does not apply"); a bucket never
  versioned returns no Status (GetBucketVersioning). The evidence says `bucketVersioning:
  unknown`. The fix never adds a `NoncurrentVersionExpiration` rule: deleting old versions is
  the customer's decision. Which versions a generated object list includes is not stated in
  the Batch Operations docs (they say only that without version IDs an operation acts on the
  latest version); the stop covers that too.
- How to do it: check versioning; save the lifecycle configuration to
  `<bucket>-<rule id>-lifecycle.json` (each S3 rule its own file, so applying both rules to one
  bucket keeps the original); remove the transition to the class; change any upload that asks
  for the class; then copy only the flagged class's objects in place with an S3 Batch
  Operations job (`aws s3control create-job`, operation `S3PutObjectCopy` with
  `StorageClass` STANDARD and the same bucket as target, and a generated object list,
  `S3JobManifestGenerator`, filtered with `MatchAnyStorageClass` on the flagged classes).
  The list is written out (`EnableManifestOutput` true, `ManifestOutputLocation` under
  `cloudoptics-batch-manifest/` in the bucket, format `S3InventoryReport_CSV_20211130`) and
  the job is created with `--confirmation-required`, so it waits in Suspended: `describe-job`
  shows the object count and where the list is, and only `update-job-status
  --requested-job-status Ready` starts it (a job left Suspended for 30 days fails). Console:
  Properties tab, Bucket Versioning first; Management tab, Lifecycle rules; Batch
  Operations, Create job, generate and save the object list with the storage-class filter,
  Copy; review the job, then Run job. Rollback: put the saved lifecycle configuration back.
  Notes: the IAM role Batch Operations assumes needs, as AWS's example for copying,
  `s3:GetObject`, `s3:GetObjectAcl`, `s3:GetObjectTagging`, `s3:ListBucket`,
  `s3:PutObject`, `s3:PutObjectAcl`, `s3:PutObjectTagging`, plus
  `s3:PutInventoryConfiguration` to generate the list and `kms:Decrypt` and
  `kms:GenerateDataKey` for objects encrypted with a KMS key; objects over 5 GB fail and are
  listed in the job report, to copy one by one.

### R14_s3_int_frequent: S3 Intelligent-Tiering with nothing to tier

- Detects: a bucket in S3 Intelligent-Tiering where no data left the Frequent Access tier in
  30 days, so the monitoring fee bought nothing.
- Reads: `TimedStorage-INT-FA-ByteHrs`, `TimedStorage-INT-{IA,AIA,AA,DAA}-ByteHrs`,
  `Monitoring-Automation-INT`.
- Formula: saving = the monitoring fee over the 30 days. Frequent Access storage and
  requests cost the same as S3 Standard in every Region (Price List, tested), so the fee is
  the whole difference. Intelligent-Tiering has no minimum storage duration and no retrieval
  fee (storage classes page), so the move pays no early-delete or read charge.
- Data age: AWS moves an object to Infrequent Access after 30 consecutive days without
  access, so "nothing moved" means something only for data older than 30 days. The loader
  reads the Intelligent-Tiering usage types over `HISTORY_DAYS` (62: two windows and the
  still-billed margin; every other line over 30). Age and growth are one test: the newest
  complete day's Frequent Access data must be at most `INT_GROWTH_LIMIT` (2) times the
  anchor day's,
  `WINDOW_DAYS + STILL_BILLED_DAYS` (32) days before the newest bill day. Nothing billed on
  the anchor day counts as 0 GB, so it fails. A bucket filled on 1 Sep and read on a 30 Sep
  bill has nothing old enough: nothing (tested: reviewer scenario S1, and the 29 Aug /
  30 Aug boundary). A separate "anchor day billed" check would be the same test twice; the
  first mutation run showed it (mutant W1 survived), so it was folded in.
- Conditions (fail closed): as above, plus Frequent Access billed on ≥ 28 days of the window
  (gaps mean the data billed now may be newer than it looks; tested with 20, 27 and 28 days)
  and within `STILL_BILLED_DAYS` of its end; no bytes in any lower tier over the whole 62 days
  (data that moved in August and was read back shows the tiering works); the age and growth
  test above (new data may still cool).
- One-off cost: per monitored object (the `Monitoring-Automation-INT` quantity of the newest
  complete day, nothing recommended without one; objects under 128 KB are not monitored and
  are not copied) a COPY request and a
  Batch Operations object (0.000008), plus the job (0.25). At list prices that is 3.2 months
  of the fee; recommended only within `MAX_PAYBACK_MONTHS` (6), so a tenant with a private
  discount on the fee may get nothing (tested at 6.7 and 5.7 months).
- Confidence: medium (the access pattern may change). Notes: `access_pattern_may_change`,
  `one_off_copy_cost`.
- Risk: environment + `loses_automatic_tiering` (10).
- How to do it: as above (versioning stop, own lifecycle backup file, object list written
  out, job confirmed after review), with the Batch Operations object list filtered to
  `INTELLIGENT_TIERING` and `ObjectSizeGreaterThanBytes` 131,071 (the monitored objects).

### R3b_rds_piops_gp3: RDS io1/io2 storage whose IOPS gp3 includes

- Detects: an RDS DB instance on io1 or io2 whose provisioned IOPS fit inside what gp3
  includes at no charge.
- Reads (per DB ARN): `RDS:PIOPS`, `RDS:Multi-AZ-PIOPS`, `RDS:IO2-PIOPS`,
  `RDS:Multi-AZ-IO2-PIOPS` (IOPS-Mo) and `RDS:PIOPS-Storage`, `RDS:Multi-AZ-PIOPS-Storage`,
  `RDS:PIOPS-Storage-IO2`, `RDS:Multi-AZ-PIOPS-Storage-IO2` (GB-Mo). Not read: Multi-AZ DB
  clusters (`RDS:Multi-AZCluster-*`, or `:cluster:` in the ARN) and SQL Server mirroring
  (`RDS:Mirror-*`).
- Provisioned IOPS and GB per day = the day's IOPS-Mo or GB-Mo quantity × days in that month
  (the charges are prorated); the threshold uses the highest day of the window, not today's
  (a database lowered from 5,000 to 3,000 IOPS mid-window is left alone, tested). IOPS now
  and GB now (the cost, the current configuration and the rollback's `--iops`) are those of
  the newest complete bill day: a partial newest day would put back 375 IOPS where the
  database has 3,000, under RDS io1's minimum of 1,000 (tested: round 2, probe P4).
- One setting on the complete day (review round 3, S1): the complete day's IOPS and GB must
  equal the day before's, within half a unit (`STEADY_WITHIN`; IOPS and GiB are whole
  numbers). A database made, or whose IOPS or storage changed, during the complete day is
  billed a blend of two settings it never had: 10,000 IOPS made at 18:00 reads as 2,500,
  and 1,000 raised to 10,000 at 21:00 reads as 2,125, both under gp3's 3,000 (probes Q10a,
  Q10b). Nothing is recommended until two whole days show one setting.
- One volume type and deployment over the window: the rates are the window's, so a database
  that changed from io1 to io2, or from Multi-AZ to Single-AZ, in the window would be priced
  partly at rates it no longer pays. It is left alone, whatever order the lines arrive in
  (tested: round 2, probe P4b; this replaces round 1's "newest day's type").
- gp3 includes 3,000 IOPS and 125 MiB/s at every size and engine; 12,000 IOPS and 500 MiB/s
  from 400 GiB (200 GiB for Oracle), not for SQL Server (RDS DB instance storage page). From
  the bill alone the engine is unknown, so the baseline is 3,000; with the scanned database
  (matched by ARN) the engine and size give the larger one.
- Formula: now = IOPS now × the DB's own IOPS rate + GB now × its own GB rate; after = GB now
  × its GB rate × (1 + `GP3_GB_MARGIN`). The Price List of 25 Dec 2026 (every Region, engine
  and deployment, recorded in `tests/fixtures/pricing/rules_4c_prices.json`) never prices gp3
  more than 2.34% above io1 or io2 per GB for the same engine and deployment (Oracle io2 in
  ap-northeast-2); the margin is 3%.
- Fails closed: highest IOPS above the baseline; IOPS no longer billed in the last 2 days;
  the volume type or deployment changed in the window; nothing billed on the newest complete
  day, or a different IOPS or GB on the day before it.
- Confidence: from the days billed; note `throughput_not_on_bill`.
- Risk: environment + `throughput_unchecked` (15: io1/io2 can give more than 125 MiB/s) +
  `latency_less_steady` (5, io1: gp3 is single-digit ms 99% of the time, io1 99.9%) or
  `lower_latency_lost` (15, io2: sub-millisecond).
- How to do it: `describe-valid-db-instance-modifications` (go ahead only if it lists gp3),
  then `modify-db-instance --storage-type gp3`. Rollback: back to io1/io2 with the same IOPS
  (possible after six hours).

### R15_idle_vpc_endpoint: VPC interface endpoint with no traffic

- Detects: an interface VPC endpoint billed `VpcEndpoint-Hours` with no `VpcEndpoint-Bytes`
  in 30 days. Not a move: M1 is about gateway endpoints replacing NAT traffic.
- Formula: monthly = cost billed / (days billed × 24) × 730 (an endpoint is billed per hour
  per Availability Zone; PrivateLink pricing), as R10 prices an idle NAT gateway.
- Fails closed: no `VpcEndpoint-Bytes` line on the whole bill carries a resource ID (the CUR
  line item page says the resource ID "is blank for usage types that aren't associated with
  an instantiated host, such as data transfers": then traffic cannot be told apart from no
  traffic); any bytes; deleted in the last 2 days; not billed every day since the first day
  of the window: the last unbroken run of billed days must start on that day (an endpoint
  created on 28 Sep has not shown 30 days without traffic, tested: reviewer scenario S7; nor
  has one billed on day 1 and again from day 21, deleted and made again under the same ID or
  with bills missing, tested: round 2, N6). Gateway Load Balancer endpoints (`VpcEndpoint-GWLBE-*`) and
  resource endpoints are not read.
- Endpoints an AWS service creates and manages (`RequesterManaged` true in the
  `describe-vpc-endpoints` output: "Indicates whether the endpoint is being managed by its
  service") are removed from that service, not deleted. The bill does not say which these
  are, so the first fix step saves the description and the notes and the first console step
  say to stop if it shows requester-managed.
- Risk: environment + `rare_jobs_may_use_it` (10).
- How to do it: save `describe-vpc-endpoints` output, then `delete-vpc-endpoints`. Rollback:
  `create-vpc-endpoint` from the saved configuration.

## No double counting

- Same resource: all four rules attach to one resource per bucket, database or endpoint
  (S3 and endpoints: a stable id from account, Region, type and name; RDS: the scanned
  database when its ARN matches). The engine's store keeps the highest priority as primary
  and marks the others `primary_of`; totals, lists and exports leave those out. So R14's two
  rules on one bucket, and R3b with R4 (idle database), R6b or R7 on one database, count once
  (tested, including through the API summary).
- Different usage types: the two S3 rules read disjoint usage types and their copy jobs
  filter disjoint storage classes (tested); R15 reads only `VpcEndpoint-*` and R10 only
  `NatGateway-*` (tested on one bill).
- R8 (Savings Plan): S3 storage, RDS storage and VPC endpoints are not Savings Plan eligible,
  so R8's netting of R4 to R7 needs nothing new.
- Credits, refunds and discounts: not usage (ChargeCategory Credit or Adjustment), never in
  `cost_resource_daily`; a saving is the usage cost before them (tested with Credit, Refund,
  EdpDiscount and BundledDiscount lines on the same resources).

## Review of PR #224 (25 Dec 2026)

The independent review asked for changes; each is fixed with a test that failed on the
reviewed code (RED) and passes now:

| Finding | Fix | Tests |
|---|---|---|
| R14_s3_int_frequent cannot see data age | 62 days of Intelligent-Tiering lines; growth measured from the day 32 days before the bill's end, where nothing billed counts as 0 GB | `test_intelligent_tiering_needs_data_older_than_30_days`, `test_the_intelligent_tiering_lines_read_over_two_windows`, `test_from_the_stored_bill_to_the_api` |
| R14_s3_ia_reads: one month of reads as a monthly saving at high confidence | Fee days counted; ≥ 4 needed; saving must hold without the costliest day; confidence from fee days | `test_s3_reads_on_one_day_are_not_a_monthly_saving`, `test_s3_reads_must_be_a_habit_and_set_the_confidence`, `test_s3_ia_saving_must_hold_without_the_costliest_day` |
| The fix copied every class in the bucket | S3 Batch Operations job over a generated object list filtered on the flagged classes (below) | `test_only_the_class_that_costs_more_is_priced_and_moved`, `test_two_classes_that_both_cost_more_are_moved_together`, `test_intelligent_tiering_with_nothing_leaving_frequent_access` |
| One-off costs not shown | One-off upper bound and payback in the evidence; nothing past 6 months | `test_s3_ia_move_must_pay_back_within_six_months`, `test_intelligent_tiering_move_must_pay_back_within_six_months`, `test_glacier_instant_retrieval_read_a_lot_counts_its_90_day_minimum` |
| R15 on a partial window (and R10, pre-existing) | Billed since the window's first day | `test_vpc_endpoint_newer_than_the_window_is_left_alone`, `test_billing_rules.py::test_nat_gateways_with_traffic_short_history_arns_and_deleted_ones` |
| Mutants B1 (today's IOPS) and W2 (28 → 14 days) survived | Tests that kill them | `test_rds_iops_lowered_in_the_window_is_judged_by_its_highest`, `test_intelligent_tiering_with_gaps_in_its_window_is_left_alone` |
| R3b volume type from an arbitrary line | Newest day's line; round 2 replaced it: a database whose type or deployment changed is left alone | `test_rds_type_or_deployment_changed_in_the_window_is_left_alone` |
| R15 RequesterManaged | Checked in the saved description | `test_idle_vpc_interface_endpoint` |
| Evidence dollars rounded in the rule | Unrounded; rounded once at display | `test_rds_io1_whose_iops_gp3_includes` |
| Wording | "Average data stored (GB)", "provisioned IOPS" | `test_s3_data_read_too_often_for_standard_ia`, `test_rds_io1_whose_iops_gp3_includes` |

R10 (`R10_idle_nat`) had the same partial-window gap before this PR: a gateway created ten
days before the bill's end was recommended for deletion at low confidence. It now needs the
whole window too (rule version 3). Version numbers are not part of the fingerprint
(`provider:rule:account:region:resource`), so the bump does not reopen or reset stored rows:
every run re-evaluates every rule, and a stored R10 row the rule no longer finds goes through
verification (round 2, S1: it expires unless the bill shows the gateway gone).

## Review of PR #224, round 2 (25 Dec 2026)

The second review asked for changes; each fix has a test that failed on the reviewed code
(RED) and passes now:

| Finding | Fix | Tests |
|---|---|---|
| B1: the newest bill day, still filling, read as "now" | `billing.complete_day`: the day before the newest. The IA one-off GB, the Intelligent-Tiering growth test and object count, and R3b's IOPS, GB, current configuration and rollback come from it; nothing billed that day, nothing recommended | `test_now_quantities_come_from_the_newest_complete_day` (probes P1e, P2d, P4) |
| S1: a rule that stops firing counted as done | Bill checks for R3b, R10, R14 (both) and R15 (below); otherwise the row expires | `test_the_bill_shows_whether_the_charge_stopped`, `test_the_bill_shows_whether_the_bucket_moved`, `test_a_rule_that_stops_finding_it_is_not_a_fix` (probe P6) |
| S2: a burst of reads passed the habit test | Fee days in at least 3 of the window's 4 weeks | `test_s3_reads_must_come_back_week_after_week` (probes P2b, P2c) |
| S3: R3b blended rates across a type or deployment change | Left alone | `test_rds_type_or_deployment_changed_in_the_window_is_left_alone` (probe P4b) |
| S4: no review step; versioned buckets | Object list written out, job confirmed by a person, versioning checked first and a stop | `test_s3_data_read_too_often_for_standard_ia`, `test_both_s3_rules_say_versioning_is_not_known` |
| S5: both S3 rules saved the lifecycle to one file | `<bucket>-<rule id>-lifecycle.json` | `test_two_s3_rules_on_one_bucket_count_once` (probe P3b) |
| N1: the Copy role's permissions | As AWS's example, plus the list and KMS | `test_s3_data_read_too_often_for_standard_ia` |
| N2: rounding mutants survived | Test values with fractions of a cent | `test_evidence_dollars_keep_fractions_of_a_cent` |
| N6: `_whole_window` read only the first billed day | The last unbroken run must start on the window's first day (R10 and R15) | `test_idle_resources_need_an_unbroken_window`, `test_vpc_endpoint_billed_by_arn_and_by_id_is_one_endpoint`, `test_billing_rules.py::test_nat_gateways_with_traffic_short_history_arns_and_deleted_ones` |

### Verification from the bill (S1)

Verification (`recommendations/verification.py`) used to count a bill-only row as done as
soon as its rule stopped finding it. That also happens when nothing was fixed: the NAT
gateway carried traffic, the endpoint carried a GB, the database's IOPS went up. R3b, R10,
R14 and R15 now have checks that read the resource's bill lines on the newest complete bill
day of its account (`cost_resource_daily`, matched by ID, ARN or ARN suffix, in its Region):

- R10: no `NatGateway-Hours`. R15: no `VpcEndpoint-Hours`.
- R3b: no io1/io2 IOPS line and an `RDS:...GP3-Storage` line (a deleted database is not this
  fix).
- R14: the bucket's GB in the moved classes (the flagged Standard-IA, One Zone-IA or Glacier
  Instant Retrieval classes; for Intelligent-Tiering every tier) at most
  `LEFT_BEHIND_SHARE` (10%) of the average GB the rule saw, and S3 Standard storage billed
  (the objects were moved, not deleted). The 10% allows objects over 5 GB, which Batch
  Operations does not copy, and Intelligent-Tiering objects under 128 KiB.

When the rule no longer finds the resource and the charge has not stopped, the row becomes
`expired`, not `resolved_externally`: it is not counted as realised savings, and the next run
reopens it if the rule finds it again (`engine.UPSERT`). An open row whose charge stopped is
`verified` (found done without being marked done), as for scanned rules.

### Answers recorded

- N5, `StorageObjectCount`: the S3 usage-type table lists it ("The number of objects
  stored within a given bucket", Count, daily). Ingestion keeps every usage line with a
  resource ID in `cost_resource_daily`, zero cost included, so it would reach the table if
  the export carries it per bucket; but the bill loader does not read it and no recorded
  export shows it. Not used: the Standard-IA object bound stays GB × 8,192 and the
  Intelligent-Tiering count stays the monitoring quantity.
- N7 (left as is): when both S3 rules fire on one bucket, `primary_of` keeps one as primary
  and the other as its alternative, so the totals count only one of two savings that could
  both be taken. That under-counts, the safe direction.

## Review of PR #224, round 3 (26 Dec 2026)

The third review asked for changes; each fix has a test that failed on the reviewed code
(RED) and passes now. `verified` is final (`engine.UPSERT` reopens only `expired` and
`resolved_externally`), so a check from the bill must never say done on a bill that is late
or incomplete.

| Finding | Fix | Tests |
|---|---|---|
| B1: a bill day missing for the account read as "the charge stopped" | A day counts only when the account has bill lines in the row's Region that day; the check must hold on the two newest complete days; hours (R10, R15) or IOPS (R3b) on the newest day, still filling, mean it still runs | `test_a_missing_or_partial_bill_day_is_not_a_stop`, `test_a_bill_day_missing_in_the_region_is_not_a_stop` (probe Q11, analysis and daily job; also a gateway and endpoint billed again on the still-filling day, and one gone on the complete day only) |
| B2: one newest day for the whole workspace | `billing.newest_bill_days`: each account's newest day over all of its lines. The engine gives it to the rules (`Context.bill_ends`) and the loader (each account's 30 days); the verification calls it too | `test_each_account_reads_its_own_newest_and_complete_day` (probe Q9), `test_each_account_s_bill_ends_on_its_own_day` (mutant V13), `test_the_engine_ends_each_window_on_the_account_s_newest_day` (the newest day comes from lines the rules do not read) |
| S1: R3b read a blend of two settings | The complete day's IOPS and GB must equal the day before's | `test_rds_setting_must_be_steady_on_the_complete_day` (probes Q10a, Q10b) |
| S2: data deleted counted as moved; any service's line by ID suffix | `standardGb` stored by both S3 rules; moved only when S3 Standard grew by 90% of the GB the rule saw, on both days; each check reads its rule's own service (AmazonS3, AmazonEC2, AmazonVPC, AmazonRDS) | `test_deleted_data_is_not_moved_data` (probe Q12), `test_the_bill_shows_whether_the_bucket_moved`, `test_a_deleted_bucket_is_not_moved_whatever_is_named_like_it` (probe Q15, with a 3,000 GB log group) |
| N1: `describe-job` read `Manifest.Location.ObjectArn` | A job made by a manifest generator reports its list in `GeneratedManifestDescriptor.Location.ObjectArn` (JobDescriptor, S3GeneratedManifestDescriptor) | `test_s3_data_read_too_often_for_standard_ia` |
| N2: weeks move with the window | Kept and recorded (R14_s3_ia_reads above) | probe Q8 |

### Verification from the bill, as of round 3

For each row of R3b, R10, R14 or R15 the check reads three days of its account's bill
(`billing.newest_bill_days`, the same newest day the rules use): the two newest complete
days and the newest day, still filling.

- Both complete days must be known: the account has bill lines (any service) in the row's
  Region that day. A day without any is missing (a late export, a load not done yet), and a
  charge absent from it says nothing. Until both are known the row stays as it is (or
  expires, if the rule no longer finds it), and the next check looks again.
- The check must hold on both: a charge gone on one day only may be a late line, or the
  resource deleted that day; a day later it is decided.
- The newest day, still filling, cannot show a stop, but it can show a start: any
  `NatGateway-Hours` (R10), `VpcEndpoint-Hours` (R15) or io1/io2 IOPS (R3b) on it means the
  resource still runs.
- Only lines of the rule's own service count (product code, as on the bill and in the Price
  List: NAT gateway hours are AmazonEC2, endpoint hours AmazonVPC): a CloudWatch Logs log
  group named `/aws/s3/media-archive` bills `TimedStorage-ByteHrs` too.
- R14: S3 Standard is a growth, not a presence. Both S3 rules store the bucket's own S3
  Standard GB of the complete day when they find it (`standardGb`); moved means the moved
  classes are at most `LEFT_BEHIND_SHARE` (10%) of the GB the rule saw and S3 Standard grew
  by at least the other 90%, on both days. A row without `standardGb` (none exist: the field
  comes with the rules) is not verified. The engine refreshes `current_config` each run that
  still finds the bucket, so a move spread over several runs may never show the growth
  against the last run's `standardGb`: the row then expires instead of being verified (the
  safe direction, no saving credited), and is reopened if found again. Standard growing
  from new uploads while the old class is deleted can still pass; the bill cannot tell those
  apart.

### Copy only the flagged class, or fail closed on mixed buckets

Two honest options were weighed. Failing closed when the bill shows another non-Standard
class in the bucket would still leave the fix as `aws s3 cp --recursive`, which also
rewrites the bucket's S3 Standard objects (a COPY request each) and any class added after
the bill was read; and it would drop every bucket that mixes classes, which is the common
lifecycle layout. An S3 Batch Operations job with a generated object list filtered on
`MatchAnyStorageClass` copies exactly the objects whose cost the rule priced, and nothing
else, in one job that reports its failures. The one-off cost of that job is in the payback
test above. So the rule copies only the flagged class, and the console steps follow the same
path (Batch Operations, generate the object list with the storage-class filter).

### What the test bills are

The bills in `test_bill_rules_4c.py` are CUR 2.0 tables made by `tools/cur-fixture` with the
usage types, units, resource ID shapes and prices AWS documents (Sources), read through the
real ingestion path. They are not exports recorded from an AWS account. The PRD exit gate
"New rules each tested against real or recorded bills" is therefore only partly met: a run
on a recorded export from the pilot tenant is still owed (founder decision 4).

## Review of PR #224, round 4 (30 Dec 2026)

The fourth review found the pull request ready with nits. Each fix has a test that failed on
the reviewed code (RED) where the nit was a behaviour, and the record is in the pull request.

| Finding | Fix | Tests |
|---|---|---|
| S-r4-1: a row marked done was checked for the S3 move with no end, so a bucket whose old class was deleted could later pass on S3 Standard growing from other writes | The growth is read only on bill days up to 10 days after the row was marked done (`VERIFY_WITHIN`, 72 hours, then `GROWTH_READ_FOR`, 7 days); later the row stays `not_verified` | `test_a_move_counts_only_within_ten_days_of_being_marked_done` (probe r1) |
| S-r4-2: `newest_bill_days` read every bill line of the workspace, twice per analysis | Read once per analysis (the engine passes its `bill_ends` to `verify`; the daily job reads it itself), from a new index, `cost_resource_daily_newest_day_idx` (migration 0093, built concurrently) | `test_an_analysis_reads_the_newest_bill_days_once`, `test_newest_bill_days_are_the_grouped_ones`, `test_newest_bill_days_read_the_index`, `test_0093_round_trip`, `test_a_rerun_of_0093_rebuilds_an_invalid_index` |
| N-r4-1: the Jira issue wrote whole numbers as "3.0 months" and "2040.0" | Numbers as JavaScript writes them (`_js`), as the web page does | `test_evidence_values_read_as_on_the_page` (probe r4) |
| N-r4-2: a Region with no other bill lines | Recorded below | probe r2 |
| N-r4-3: mutant B1-7 was called equivalent | It is equivalent only at real prices: at 20 times the list monitoring fee it finds a bucket whose objects now are not known. A test at that rate now kills it | `test_intelligent_tiering_without_a_fee_line_on_the_complete_day_is_left_alone` (probe r7b) |
| N-r4-4: the newest days counted disconnected connections | Left out, as `LOAD_BILLING` does | `test_a_disconnected_connection_s_bill_does_not_move_the_newest_day` |

### Verification from the bill, as of round 4

- **How long the S3 move is read.** Both S3 rules verify a move by S3 Standard growing by the
  GB that left the class, against `standardGb` stored when the row was marked done. A bucket's
  Standard data also grows from its other writes, so the longer after the fix the bill is
  read, the more the growth says nothing about the move. The growth therefore counts only on
  bill days (UTC dates, as on the bill) up to 10 days after the row was marked done: the 72
  hours a fix has before it is `not_verified`, then 7 more days. Ordinary bill lag needs no
  slack, since each run reads the two newest complete days again. The 7 days cover a copy
  job run or confirmed late, or a gap in bill delivery. After that the row stays
  `not_verified`, never `verified`. A copy that finishes on day C shows once C+1 and C+2
  are complete, so it must finish within about 8 days of the row being marked done; the
  fix steps (console and commands) therefore say to mark the row done once the Batch
  Operations job's status is Complete, not when it is created. A copy confirmed later
  still fails safe: the row stays `not_verified` for a real fix (review of #224, round 5:
  N-r5-2). The stop of a charge (R10, R15, R3b) has no such limit:
  a charge that stopped is a fix whenever it is seen. An open row (never marked done) is
  checked once, at the run after the rule stops finding it, so it needs no limit.
- **Why not "growth only across the days the class left".** That was the review's first
  choice. Taking the bill day the class was last billed as the start still leaves the end
  open: the complete days move on every day while the start stays fixed, so a deleted class
  could pass on later uploads just the same. A copy that runs over midnight leaves the class
  on that day's bill, so Standard on that day already holds moved data and the growth from it
  under-counts the move. And it needs more bill history per row than the three days read now.
  The 10-day limit bounds the window directly.
- **A Region with no other bill lines.** A Region with no other bill lines is never "known",
  so such a fix shows as expired, never verified (fails safe). For example, a NAT gateway
  that was the account's only line in its Region and is deleted: no line in the Region on
  either complete day, so nothing absent counts.
- **The newest days, once and from an index.** The engine reads each account's newest bill
  day once, gives it to the rules and the loader, and to the verification that follows in
  the same transaction, so the rules and the check read the same days. The daily job, which
  runs no analysis, reads it itself. The query leaves out disconnected connections, as the
  loader does: a disconnected connection's newer days would make a day the other connections
  have not billed yet the "complete" day. It walks the distinct account and connection pairs
  on `cost_resource_daily_newest_day_idx` (tenant, provider, account, connection, day) and
  reads each pair's newest day from the end of its range. `cost_daily`'s index by account
  and day was not used: `cost_daily` holds every bill line, while `cost_resource_daily` holds
  only usage lines with a resource ID and an account, so an account's newest day can differ
  between the two. Migration 0093 builds the index concurrently outside the migration's
  transaction (Alembic's autocommit block), with the 15-minute build timeout of 0070, and a
  re-run drops and rebuilds an index a cancelled build left invalid.

## Check with moves (not built)

| Rule id | Plain title | Why not built |
|---|---|---|
| `R16_lambda_provisioned_idle` (mostly unused) | Lambda provisioned concurrency paid for but mostly unused | Overlaps M21 (built), which uses metrics and answers. Only the never-used case is built as R16 (C7, "Second set" above). R8 nets it, which can leave R8 a little high (see "R16" below) |
| `R18_rds_multi_az_nonprod` | Multi-AZ on a database tagged non-production | Sits next to M12 (the opposite direction) and M8 (schedules); needs the answers. Default: stays with the moves, because a tag does not prove the down-time answer |

## Left out, with the reason

- RDS gp2 to gp3: RDS gp3 costs the same per GB as gp2 in 60 of 74 Region and deployment
  pairs and more in 13 (Price List, 25 Dec 2026): no saving to recommend.
- RDS backup storage beyond the free allowance (`RDS:ChargedBackupUsage`): no saving can be
  bounded from the bill (it depends on retention and change rate), and the resource ID shape
  is not documented.
- RDS "idle-ish" instances from the bill: the bill shows instance hours, not use. R4 covers
  idle databases from metrics.
- S3 Transfer Acceleration: its usage types are not in the AmazonS3 offer.
- S3 Standard data never read, moved to Intelligent-Tiering or a colder class: the monitoring
  fee, the 128 KB minimums and the per-object transition fee depend on the object count and
  sizes, which the bill does not have, so no positive saving can be bounded.
- S3 incomplete multipart uploads and noncurrent versions: billed inside the class's
  `TimedStorage-*` usage types, not as their own line (S3 usage-type table).
- S3 request hotspots and inter-AZ, inter-Region and internet data transfer hotspots: the
  bill shows where the bytes are billed but no fix whose saving can be bounded. They belong in
  the 4c "Network charges view" (PRD 4c-2).
- Lambda memory right-sizing and request or duration anomalies: memory used is not on the
  bill; anomalies are FR-ANA-08.

## Second set (4c-2, built 25 Dec 2026): R3c, R17, R19, R20, R22 and R16

Built from candidates C1 to C4, C6 and C7 below, in `apps/api/src/cloudoptics/analysis/
services.py`, tested in `apps/api/tests/test_bill_rules_4c2.py`. C5 is dropped: the bill
does not show which Resolver endpoint a DNS query went through. Each rule keeps the first
set's conditions (30-day window, billed within the last 2 days, USD 1.00 minimum, the
tenant's own rates, the ignore tag, confidence from the days billed) and the guards the PR
#224 review asked for:

- **Whole window.** A rule that says something went unused for 30 days (R16, R19, R20, R22)
  or weighs a month of use (R17) needs the resource billed every day since the window's
  first day: the last unbroken run of billed days must start there (`_whole_window`, as
  fixed in the #224 review, round 2). A newer one, or one with a gap (a stream deleted and
  made again under the same name, or bills missing), gets nothing, not a low-confidence
  guess. R3c prices a change from rates, not from a month of use, so a newer volume
  gets a lower confidence and the same saving (as R3b).
- **Distinct fee days.** None of these savings comes from occasional fees (as R14's reads
  did): R17's reads and writes are a cost of the change, summed over the whole window and
  priced at the highest daily rate.
- **One-off cost and payback.** None of the changes has a charge of its own: EBS "There is
  no charge to modify the configuration of a volume" (Elastic Volumes page); a DynamoDB table
  class update is a background process with no listed charge; deleting a stream, removing a
  subnet association, cancelling a reservation or removing provisioned concurrency stops a
  charge. Payback is immediate, so no payback evidence is shown.
- **Fail closed.** Each rule's conditions below. Money is not rounded in the rules or the
  evidence (`hourlyUsd`, `storageUsd`, `throughputUsd`, `iopsUsdMonth`); the store rounds the
  saving once and the web rounds for display.

| Rule id | Saving | Fails closed when |
|---|---|---|
| `R3c_ebs_io1_gp3` | now = GB × own io1 GB rate + IOPS × own IOPS rate; after = gp3 at the Region's list price with the same IOPS (at least 3,000) and io1's throughput at that IOPS (at least 125 MiB/s) | the volume is not in the scan, the scan does not say io1 with `multiAttachEnabled` false (unknown counts as not false), the scan's IOPS differ from the bill's newest complete day, that day not billed, no gp3 list price for the Region, io2/io2a |
| `R17_dynamodb_standard_ia` | now = storage + reads and writes billed; after = storage × 0.401 + each read and write type × 1.26, at the table's highest daily rates | any usage type on the table outside the known list (an `IA-` type, vector search, vector writes, bulk puts, anything new), reserved capacity in the account and Region, no read or write line names the table, a type billed only at zero, storage not billed every day since the window's start |
| `R19_idle_kinesis_stream` | hourly charges ÷ hours billed × 730 | not billed every day since the window's start, anything written, the bill names no stream in the account and Region for the writes of the stream's own mode (PUT payload units for shard-hour streams, data in for stream-hour streams), long-term retention, any On-demand Advantage line |
| `R20_idle_client_vpn` | association-hour cost ÷ hours billed × 730 | not billed every day since the window's start, any connection hour, no connection line names an endpoint |
| `R22_unused_capacity_reservation` | UnusedBox/UnusedDed cost ÷ hours billed × 730 | not billed every day since the window's start, any hour used on any day, no reserved-hours line, a Savings Plan or RI discounted it, nothing billed, any line without a status or type, a status other than Reserved or Unused (Cancelling, Used), a type other than ODCR (Capacity Block) |
| `R16_lambda_provisioned_idle` | provisioned-concurrency cost ÷ hours billed × 730 (effective cost) | not billed every day since the window's start, any provisioned duration under any ID of the function, the line not attributed to a function, no duration line (provisioned or on-demand) names a function in the account and Region |

C6 needs migration 0090: the reserved hours (`Reservation:` / `DedicatedRes:` lines, billed
at zero) prove "unused for every reserved hour" against the `UnusedBox:` / `UnusedDed:`
hours, but they look the same for a reservation that is cancelling, so R22 reads the CUR 2.0
capacity reservation status and type columns (review of #235, B2; below). R8 sizes from
`BoxUsage`, so it never counts unused reservation hours (tested). C1's Multi-Attach check needed the scan to record it: the inventory scan now
keeps `multiAttachEnabled` from DescribeVolumes (`Volume.multiAttachEnabled`, "Indicates
whether Amazon EBS Multi-Attach is enabled"); volumes scanned before have no value, so R3c
says nothing for them until the next scan.

### R16: fingerprint shape, aliases, and M21

- **Detect.** Per bill resource ID, over the whole 30-day window: `Lambda-Provisioned-
  Concurrency[-ARM]` GB-seconds > 0 and no `Lambda-Provisioned-GB-Second[-ARM]` (provisioned
  duration) under any ID of the same function (account, Region, function name). These are
  the AWSLambda Price List usage types (groups AWS-Lambda-Provisioned-Concurrency[-ARM] and
  AWS-Lambda-Duration-Provisioned[-ARM], version 20261210235912).
- **Fingerprint.** The resource ID is `line_item_resource_id` exactly as the bill gives it.
  The CUR line-item page names "Lambda function name" as Lambda's identifier; bills seen by
  the cost map carry the function ARN, and provisioned concurrency is set on a version or
  alias (provisioned concurrency page), so the ARN may carry a qualifier
  (`arn:aws:lambda:<region>:<account>:function:<name>[:<version or alias>]`; the cost map's
  `function_arn` strips it for the same reason). R16 keeps it as it is: the fingerprint is
  `aws:R16_lambda_provisioned_idle:<account>:<region>:<resource ID>`. A bare name, an ARN and
  a qualified ARN are all accepted; anything else (blank, a layer ARN) is not attributed and
  gets nothing.
- **The check reads the whole function (review of #235, round 2: S1).** "Implemented" only
  when no provisioned concurrency is billed under any ID of the function: its name, its ARN,
  or the ARN with any version or alias (`verification._bill_ids`). Provisioned concurrency
  moved from `:live` to `:blue` is the same charge under another alias, not a fix. Two idle
  aliases are therefore verified only when both are removed. The Lambda guide: provisioned
  concurrency "must be applied to a specific version or alias", and "The maximum provisioned
  concurrency you can assign to a specific Event Function version is the Event Function's
  reserved concurrency minus the provisioned concurrency on other Event Function versions"
  (several at once).
- **Two aliases.** Billed apart under their own qualified ARNs, two idle aliases are two
  recommendations, each with its own charge and its own `--qualifier`. Provisioned duration
  under any ID of the function (another alias, a version, or the unqualified ARN) counts as
  use for all of them, so a bill that does not say which alias served the requests leaves
  the whole function alone. When the bill gives no qualifier, the fix lists the function's
  provisioned concurrency settings to a file and deletes each one by its qualifier.
- **Initialization.** The provisioned concurrency page says Lambda bills initialization even
  if the environment never serves a request. If that shows as provisioned duration, such a
  function is left alone: fail closed, never a false "unused".
- **R8.** "Compute Savings Plans apply to usage across Amazon EC2, AWS Lambda, and AWS
  Fargate", and R8's eligible spend includes `Lambda-Provisioned`. R8 nets open R16 savings
  as it nets R4 to R7 on servers (`NETTED_RULES`, `netted_savings`). R16's saving is the
  effective cost (discounted where a plan covered it, with the note
  `covered_by_savings_plan`). Where a plan covered it, removing it frees that commitment E
  for other usage now billed on demand, which leaves R8's baseline (R8 sizes from usage no
  plan covers) by E / (1 - d), d being the discount on that usage. Netting takes off only E,
  so R8 can commit a little more than it should: about USD 35 a month on USD 83 freed at a
  30% discount (review of #235, S2). Not corrected, because the usage that takes the freed
  commitment is not known; the web note says the Savings Plan suggestion can be a little
  high until the bill shows the change.
- **M21 leaves these functions to R16.** In the cost map, M21 (right-size or schedule
  provisioned concurrency from metrics) says nothing for a function whose bill shows
  provisioned concurrency and no provisioned duration (`costmap/deploy/tune.py` `_m21`,
  `test_m21_leaves_unused_provisioned_concurrency_to_r16`). That is R16's ground even where
  R16 itself says nothing (a newer function, under USD 1.00 a month, a bill that names no
  function's duration): removing it and scheduling it would be opposite advice for one
  function. Any provisioned duration at all is M21's ground, and R16 says nothing.
- **Open: check R16 on a recorded export (review of #235, N2).** The provisioned concurrency
  page says Lambda bills initialization "even if the environment instance never processes a
  request". If that shows as provisioned duration, R16 never fires. Until R16 is run on a
  recorded export (founder decision 4), it is built but not counted among the ten rules the
  PRD asks for.
- **Open, same check: "any duration line names a function" (review of #235, round 2: N1).**
  R16 believes "no provisioned duration" only where a provisioned or on-demand duration line
  names a function in the account and Region (B3 above). That a bill which names functions
  for some duration lines names them for every one is a belief about how the CUR attributes
  Lambda duration, not something AWS documents; the recorded-export run checks it with N2:
  every `Lambda-*GB-Second*` line of the export has a resource ID.

## Review of PR #235, round 1 (25 Dec 2026)

| Item | Change | Tests |
|---|---|---|
| B1: R17 priced charges it did not know | The loader reads every line billed to a table's ARN (`DYNAMODB_TABLE`), not only the usage types it prices. R17 says nothing when the table has any usage type outside `DYNAMODB_KNOWN`: storage, the read and write types it prices, and nine types AWS prices the same in both classes (backups, PITR, restores, exports, imports, Streams, change data capture). Vector search, vector writes and bulk puts cost more in Standard-IA (vector search up to 1.27 times, AmazonDynamoDB Price List 20261210175451; the pricing page: "125% on requests") and are not priced, so the table is left alone; no twin is priced at a highest ratio | `test_every_line_billed_to_a_dynamodb_table_is_loaded`, `test_dynamodb_charges_that_cost_more_in_standard_ia_leave_the_table_alone` (probe P3) |
| B2: R22 could not see cancelling, commitments or Capacity Blocks | Ingestion keeps the CUR 2.0 `capacity_reservation_capacity_reservation_status` and `_type` per resource and day (migration 0090; null unless every line has one). R22 says nothing on a missing status or type, Cancelling, Used, or a type other than ODCR. The bill has no commitment end date, so the evidence says the commitment is unknown, the fix reads `State`, `ReservationType` and `CommitmentInfo.CommitmentEndDate` before cancelling and stops while a commitment runs, and the action is marked "cannot be undone". `tools/cur-fixture` writes the three columns only on Usage, SavingsPlanCoveredUsage and DiscountedUsage lines with an ARN, as the dictionary documents | `test_unused_capacity_reservation`, `test_capacity_reservation_cancelling_a_block_or_no_status_is_left_alone` (probe P4), `test_capacity_reservation_columns_through_ingestion`, `test_ingestion_stores_the_capacity_reservation_columns`, `test_from_the_stored_bill_to_the_api` |
| B3: "attributed somewhere" failed open | R19 records which write type the bill names, per account and Region, and needs the stream's own mode's type: PUT payload units for shard-hour streams, data in for stream-hour streams. R16 needs a provisioned or on-demand duration line (`Lambda-GB-Second[-ARM]`, now loaded) naming a function in the account and Region | `test_kinesis_writes_must_be_named_for_the_streams_own_mode` (P1), `test_lambda_no_request_is_believed_only_where_the_bill_names_functions` (P2) |
| S1: M21 did not defer to R16 | Built in `tune.py` with no schema change (see "R16" above) | `test_deploy_tune.py::test_m21_leaves_unused_provisioned_concurrency_to_r16` |
| S2: R8 netting can commit more | The claim is corrected in `commitments/service.py`, this ADR (above) and the web note; no new machinery | (wording) |
| S3: a gap passed as a whole window | R19 and R22 (and R16, R17, R20) use #224's `_whole_window` (the last unbroken run starts on the window's first day); the old tests now expect nothing | `test_kinesis_threshold_partial_month_and_accounts` (probe P5), `test_capacity_reservation_dedicated_threshold_partial_and_accounts`, `test_client_vpn_threshold_partial_month_and_accounts`, `test_lambda_provisioned_concurrency_needs_the_whole_window`, `test_dynamodb_already_standard_ia_reserved_or_unattributed_is_left_alone` |
| S4, N5: mutants that survived | Tests for a scan without `MultiAttachEnabled` (kept as unknown, not false), a reservation fully used on the newest day or covered on one day, scan IOPS above the bill's, the ignore tag on a scanned volume, a gap in a DynamoDB table's storage, a table switched to Standard-IA in the window, and a 12-digit layer ARN. R17's 28-day guard is gone: `_whole_window` with `_still_billed` already means at least 28 billed days, so its mutant cannot be killed | `test_inventory.py::test_scan_stores_resources_and_access`, R3c, R17, R22 and R16 tests above |
| N1: R3c read the newest day, often partial | Reads the newest complete bill day (the day before the newest) and says nothing if the volume was not billed that day | `test_ebs_io1_reads_the_newest_complete_bill_day` (P6) |
| N2: R16 may never fire | Open item: check on a recorded export; not counted among the ten until then ("R16" above) | (none) |
| N3: R16's saving was 30 days | Cost ÷ hours billed × 730, as the other rules | `test_lambda_provisioned_concurrency_never_used`, `test_lambda_threshold_and_bill_shapes_it_cannot_read` |
| N4: 4c-1 marked done | `prd-trace.yaml` marks 4c-1 partial; `prd-status` regenerated | `scripts/prd_trace.py` |
| Verification | `CHECKS` for R3c (`ebs_gp3_billed`: no io1 IOPS charge and the gp3 volume billed), R17 (`dynamodb_ia_billed`: no Standard storage and Standard-IA storage billed), R19, R20, R22 and R16 (their own charge not billed). Each is "implemented" only when that charge stopped on the two complete bill days (both known); otherwise the row expires. R19: a day of a bill month in which the account bills any On-demand Advantage usage type in the Region does not count, nor does a day of the month after unless that month bills `OnDemand-StreamHour` there, and the check says so (`kinesis_on_demand_advantage`; rounds 3 and 4 below) | `test_the_bill_shows_whether_each_fix_was_made`, `test_from_the_stored_bill_to_the_api` |

**Open: R22 is built but not counted, until R22-ENABLE (review of #235, round 2).** R22 stays
in the code, and says nothing for any tenant today, for three reasons that all ship in the
separate R22-ENABLE change (this change does not touch the templates):

1. The export the access template creates (`infra/cloudformation/cloudoptics-access.yaml`,
   `billing-role.yaml`) sets only `INCLUDE_RESOURCES`, `INCLUDE_SPLIT_COST_ALLOCATION_DATA`
   and `INCLUDE_MANUAL_DISCOUNT_COMPATIBILITY`, not `INCLUDE_CAPACITY_RESERVATION_DATA` ("This
   configuration only adds data in the new columns starting November 1, 2025").
2. The export's column list (`QueryStatement`) does not select the three
   `capacity_reservation_capacity_reservation_*` columns (ARN, status, type), so even with the
   option set the export would not carry them.
3. The rule does not gate on the reservation's commitment. The bill has no commitment end
   date; the evidence says it is unknown and the fix reads it before cancelling. Gating the
   rule itself needs the scan to read `ec2:DescribeCapacityReservations` (it returns
   `capacityReservationSet`, CapacityReservation objects with `commitmentInfo`), which the
   access template does not grant.

Until then R22 is not counted among the rules that reach the PRD's "8 to 10": eight count
(R16 waits for the recorded export, above).

Sources (all read 25 Dec 2026):

- CUR 2.0 table, table configurations (`INCLUDE_CAPACITY_RESERVATION_DATA`):
  https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html
- CUR 2.0 capacity reservation columns (status Reserved, Cancelling, Used, Unused; type ODCR
  or EC2 CapacityBlocks for ML; filled when the ARN is and the line is Usage,
  SavingsPlanCoveredUsage or DiscountedUsage):
  https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-capacity-reservation.html
- CapacityReservation (EC2 API: `state` includes `cancelling`, "Capacity has been released but
  charges continue for the commitment wind-down period"; `reservationType` default or
  capacity-block; `commitmentInfo`):
  https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_CapacityReservation.html
- Cancel a Capacity Reservation ("Cancellation is irreversible"; 50% of the remaining
  commitment; Capacity Blocks cannot be cancelled):
  https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-release.html
- Amazon DynamoDB on-demand pricing (Standard-IA vector search: "40% of Standard on storage and
  125% on requests"): https://aws.amazon.com/dynamodb/pricing/on-demand/
- AWS Price List bulk API: AmazonDynamoDB 20261210175451 (34 usage types, every Region);
  AWSLambda 20261210235912 (`Lambda-GB-Second[-ARM]`, `Lambda-Provisioned-Concurrency[-ARM]`,
  `Lambda-Provisioned-GB-Second[-ARM]`).
- PostgreSQL 16 ALTER TABLE (ADD COLUMN with no DEFAULT needs no rewrite):
  https://www.postgresql.org/docs/16/sql-altertable.html

## Review of PR #235, round 2 (30 Dec 2026)

Rebased onto main after #224 merged (4cb62b10); migration 0090 now revises 0093.

| Item | Change | Tests |
|---|---|---|
| B1: a missing complete day read as "stopped" (R19, R20, R22, R16; R3c and R17 too) | The six checks are registered with #224's `bill_check`, each with its own service code (AmazonEC2, AmazonDynamoDB, AmazonKinesis, AmazonVPC, AmazonEC2, AWSLambda) and its own "still billed" test for the newest day. "Implemented" needs both of the account's two newest complete days known (the account has bill lines in the row's Region that day) with the charge absent on each, and no charge on the newest day, still filling. The round-1 unit test that took an empty bill as done without saying whether the day was known is replaced | `test_a_missing_or_partial_bill_day_is_not_a_stop` (one per check: probe Q11, one complete day only, billed on the newest day), `test_a_bill_day_missing_in_the_region_verifies_none_of_the_new_rules` (probe p1, daily job and analysis) |
| S1: R16 read one alias | The check reads every ID of the function ("R16" above) | `test_provisioned_concurrency_moved_to_another_alias_is_not_a_fix` (probe p3b, and a function named `checkout-api-v2` does not count) |
| S2: R17 matched any ID ending in the table name | R17 stores the table's ARN as billed (`currentConfig.tableArn`) and the check reads that exact ID, or the scanned ARN; no suffix match. Lines of other services are left out by `bill_check`'s service code (`BILLED_ON`) | `test_a_deleted_table_is_not_a_table_moved_to_standard_ia` (probe p3: another table's index named `orders`), `test_from_the_stored_bill_to_the_api` |
| S3: R3c read the workspace's complete day | Each rule reads its account's own newest day (`ends[account]`) and R3c its own `complete_day` | `test_ebs_io1_reads_its_own_account_s_complete_day` (probe p2), `test_each_rule_reads_its_own_account_s_newest_day` (the other five, an account three days ahead) |
| R22 not counted | The open item above; the PRD trace counts eight | `scripts/prd_trace.py` |
| N1 | Recorded with N2 ("R16" above) | (none) |
| N3: mutants that survived | A status or type on the reserved-hours line only (B2-c); a stream that switched mode in the window needs both write types named (B3-4); the saving of a resource billed 28 or 29 days is pinned (ALL-1) | `test_capacity_reservation_status_of_the_reserved_hours_counts_too`, `test_kinesis_stream_that_switched_mode_needs_both_writes_named`, `test_the_saving_is_per_hour_billed_for_a_resource_billed_28_or_29_days` |
| Jira words (#229) | The six rule names and the eighteen evidence labels the web app shows, the three amounts over the window, "Not on the bill: the first steps check it" for the commitment (and, as on the page, for bucket versioning), and GB-seconds as whole numbers | `test_jira_words.py` |
| N4 from #240 | Reload bills compares the capacity reservation status and type counts (Consequences) | `test_a_month_loaded_before_the_capacity_reservation_columns_is_reloaded`, `test_reload_compares_the_capacity_reservation_figures` |

Not changed: a stream that switched from on demand back to shards in the window is still
described as on demand (the rollback command); the fix's first step saves the stream's
settings, which give its mode. R3c's `_still_billed` test is kept although the complete-day
test already implies it (reviewer mutant R3c-2 cannot be killed).

Sources (read 30 Dec 2026):

- Configuring provisioned concurrency (a version or alias, not $LATEST; several versions at
  once; initialization billed "even if the environment instance never processes a request"):
  https://docs.aws.amazon.com/lambda/latest/dg/provisioned-concurrency.html
- DescribeCapacityReservations (response `capacityReservationSet`):
  https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeCapacityReservations.html

## Review of PR #235, round 3 (31 Dec 2026)

Rebased onto main c2bb598f (#248, FIXTURE-TAGS; first onto 24885772, #244, CI only);
migration 0090 still revises 0093; `MAPPING_VERSION` unchanged (`cur2-focus-2`).

| Item | Change | Tests |
|---|---|---|
| S-r2-1: R19's check verified a stream that only moved to On-demand Advantage | On-demand Advantage is an account-level setting for every on-demand stream in the Region, with no per-stream charge, so a stream's `OnDemand-StreamHour` lines stop while the stream stays. `_with_bill` now reads the Kinesis usage types the account bills in the row's Region on each day, from `cost_daily` (an account-level line, such as the shortfall, may carry no resource ID, and then is only there) and `cost_resource_daily` (`ACCOUNT_USAGE_ON`). A day with any On-demand Advantage usage type is not known, so the check cannot say the stream stopped (it stays open, or expires once the rule stops finding it) and `measure` never credits it. The rule and the check share one list of usage types (`services.ADVANTAGE_USAGE_TYPES`, from the Price List), which the rule's loader reads too (the channel lines were not loaded before) | `test_an_idle_stream_under_on_demand_advantage_is_not_a_fix` (the reviewer's probe, provisioned to on-demand, the shortfall alone, and the deletion control, through the daily job, the analysis and `measure`), `test_on_demand_advantage_on_a_complete_day_says_nothing_of_the_stream` (each complete day, a partial newest day, another account, Region or service), `test_on_demand_advantage_is_read_on_the_account_s_own_days`, `test_on_demand_advantage_usage_types_are_the_price_list_s` |
| N-r2-3: mutants X1 and X2 | The reviewer's probes are repo tests | `test_an_underscore_in_the_function_name_is_not_a_wildcard`, `test_provisioned_concurrency_under_any_id_of_the_function` |

On-demand Advantage usage types (AmazonKinesis Price List, offer 20261210175517, the current
one on 31 Dec 2026; the us-east-1, eu-west-1 and eu-central-1 files read):
`Advantage-BilledIncomingBytes` (data in, and the ingest shortfall),
`Advantage-BilledOutgoingBytes` (data out, enhanced fan-out, and the retrieval shortfall),
`Advantage-RetentionByteHrs` (extended and long-term retention),
`OnDemandAdvantage-QueueBytes`, `On-demand-Advantage-Channel-ProcessedBytes-S3Destination` and
`On-demand-Advantage-Channel-ProcessedBytes-S3TablesDestination`. Region prefixes as for the
other usage types: none in us-east-1 except the channel lines (`USE1-`), `EU-` in eu-west-1,
`EUC1-` in eu-central-1. Neither the pricing page nor the developer guide names them.

Sources (read 31 Dec 2026):

- Amazon Kinesis Data Streams Developer Guide, "Choose the right mode to stream in"
  (On-demand Advantage "is an account-level setting that ... provides a different pricing
  structure for all On-demand streams in the Region"; "you no longer see fixed, per-stream
  charges"; at least 25 MiB/s in and out, "charged the difference as a shortfall"; 24 hours
  before it can be turned off):
  https://docs.aws.amazon.com/streams/latest/dev/how-do-i-size-a-stream.html
- Amazon Kinesis Data Streams pricing ("There is no fixed stream-hour charge"; the minimum
  is "at the account level across all on-demand streams"):
  https://aws.amazon.com/kinesis/data-streams/pricing/
- AWS Price List bulk API, AmazonKinesis offer 20261210175517:
  https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonKinesis/current/us-east-1/index.json
  (and `/eu-west-1/`, `/eu-central-1/`)

## Review of PR #235, round 4 (31 Dec 2026)

The round-3 re-review (READY WITH NITS on fb8248bd) re-read the Price List in all 37
Regions: the six usage types are complete today and every Region prefix is stripped. It
suggested one change and raised two nits; the coordinator decided how to treat each. Base
main c2bb598f; migration 0090 still revises 0093; `MAPPING_VERSION` unchanged.

| Item | Change | Tests |
|---|---|---|
| S-r3-1: a seventh Advantage usage type would slip past the exact list | The list stays (the documented six). `services.on_demand_advantage` also takes any Kinesis usage type with "advantage" in its name, any case, after the Region prefix; the loader pattern (`KINESIS_USAGE_TYPES`, read with `~*`) loads any such type. AWS added three in 2026 (3 types in the Nov 2025 and Jul 2026 offers, 5 in Sep, 6 in Dec). On today's Price List the fallback gives the same six; a misfire only keeps R19 quiet | `test_a_new_on_demand_advantage_usage_type_counts_too`, `test_the_bill_lines_the_new_rules_load` (two new types), `test_an_advantage_day_with_no_listed_line_is_not_a_fix[new_type_only]` (the reviewer's RISK probe) |
| The metering gap: neither AWS page says how often the shortfall is metered | For R19's check, an account and Region are on Advantage on a day when they bill any Advantage line (the list or the fallback) in the day's bill month, any day up to the newest, the partial newest day included, or in the month before (`under_account_mode`, `ACCOUNT_USAGE_IN`, `ACCOUNT_MODE`). The carry from the month before is cleared when the day's month bills `OnDemand-StreamHour` for any stream in that account and Region (On-demand Standard is in effect; a shard-hour, PUT or data-in line does not clear it), and lapses after a whole bill month without an Advantage line: two months back is not carried (the coordinator's month boundary, below) | `test_on_demand_advantage_counts_for_its_whole_bill_month` (Advantage on 1 Oct only then two clean days; Advantage the month before with two clean days, alone, beside another stream's stream-hours, and with the stream still billed; Advantage two months back; the partial newest day in the same month and in a new one; complete days in two months, carried and cleared; a missing day beside Advantage in a new month, which keeps its own reason), `test_on_demand_advantage_is_carried_into_the_next_bill_month_only`, `test_on_demand_advantage_is_read_on_the_account_s_own_days`, `test_an_advantage_day_with_no_listed_line_is_not_a_fix[no_line_on_the_days]`, `test_marked_done_under_on_demand_advantage_waits_for_a_month_without_it`, `test_marked_done_in_the_month_after_on_demand_advantage_says_why` (the carried case: not verified with the Advantage note a month after the account left Advantage, then verified), `test_on_demand_advantage_on_a_complete_day_says_nothing_of_the_stream` (expectations moved to the month) |
| N-r3-1: the expired and not-verified notes gave the wrong reason | The reviewer's words. Expired, any bill-checked rule: "The rule no longer finds this, and the bill does not show the charge stopped on two full bill days, ...". R19 under Advantage has its own check code, `kinesis_on_demand_advantage` (returned when a complete day is under Advantage and the stream bills no hours on the newest day), with its own expired and not-verified notes naming the Region (`EXPIRED_SAID`, `NOT_VERIFIED_SAID`). The web's copy of the check words (`apps/web/src/lib/check-words.json`, which the recommendation page reads) had fallen behind: it lacked every bill check's words, so a verified bill-checked row showed its code. It now equals the API's `SAID` and `NOT_VERIFIED_SAID`, and a test fails when a code has no words or the two differ | `test_the_timeline_says_why_a_bill_checked_row_is_not_done`, `test_every_check_code_has_words_in_the_api_and_the_web`, `test_an_idle_stream_under_on_demand_advantage_is_not_a_fix` (the expired note), `apps/web/src/pages/Recommendations.outcome.test.tsx` |
| N-r3-2: this ADR named the earlier base and "the newest complete bill day" | Round 3's base is c2bb598f; the verification row says "two complete bill days" | (text) |

The month boundary (coordinator's decision, round 5): we never credit a saving we cannot
prove, even if that is slower. A first version counted only the day's own bill month, so
Advantage in September said nothing of two clean days in October; an account still on
Advantage whose shortfall is billed only at the end of a month could then verify a stream
early in the next month. Now the month before carries over, so the reviewer's second RISK
probe, on its own dates (Advantage 25 to 30 Sep, clean 1 and 2 Oct), is not verified. The
risk it trades: a row may stay not verified, or expire, for up to a month after the account
leaves Advantage, until that month bills a stream-hour in the Region or a whole bill month
passes without an Advantage line; a real deletion is then verified late, never credited
early. The pilot's recorded export (4c-gate) should show how the shortfall is metered.
R19's notes under Advantage say what is true in both months (round 6, the coordinator's
words): "This account was billed for Kinesis in {region} under On-demand Advantage this
bill month or the month before. On-demand Advantage has no per-stream charge, so the bill
cannot show whether the stream was deleted."

Sources: as for round 3 (read 31 Dec 2026); the earlier offers 20251118005655,
20260717054856 and 20260911124443 from the same Price List version index
(https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonKinesis/index.json), as the
reviewer read them.

## Candidates for the next rules (research, 25 Dec 2026)

C1 to C4, C6 and C7 are now built (above); C5 is dropped. The text below is the research as
it was written before building.

These are bill-only rules that repeat neither a rule (R1 to R15) nor a move (ADR-023 §6
M1 to M12, ADR-024 M13 to M36). Each one is proved by CUR 2.0 lines plus the Price List,
with no application answers. Building C1 to C6 would bring 4c-1 to 10 rules.

Every candidate shares the R10, R15 and R3b conditions:

- the 30-day window;
- billed within the last 2 days;
- a USD 1.00 minimum;
- the tenant's own rates;
- the ignore tag;
- confidence from the days billed.

When "no use" is read from an activity usage type, the rule fails closed unless the bill
attributes that usage type to a resource ID somewhere. The CUR line item page says the
resource ID can be blank for usage "not associated with an instantiated host". The pages
read don't say whether each service fills it, so it must be checked on a recorded bill
before building.

### C1 `R3c_ebs_io1_gp3`: EBS io1 volume to gp3

- **Reads** (AmazonEC2, per volume ID): `EBS:VolumeUsage.piops` (GB-Mo) and
  `EBS:VolumeP-IOPS.piops` (IOPS-Mo).
- **io1 limits** (EBS Provisioned IOPS SSD page):
  - up to 64,000 IOPS and 50 IOPS per GiB;
  - up to 500 MiB/s at up to 32,000 IOPS, reached from 2,000 IOPS;
  - above 32,000 IOPS, 16 KiB per IOPS, up to 1,000 MiB/s;
  - provisioned performance delivered 99.9% of the time.
- **gp3 limits** (General Purpose SSD page):
  - 3,000 IOPS and 125 MiB/s included;
  - up to 80,000 IOPS (500 per GiB) and 2,000 MiB/s (0.25 MiB/s per IOPS);
  - provisioned performance delivered 99% of the time;
  - the same 99.8% to 99.9% durability as io1.
- **Prices** (AmazonEC2 us-east-1, version 20261224172308):
  - io1: 0.125 a GB-Mo plus 0.065 an IOPS-Mo;
  - gp3: 0.08 a GB-Mo, plus 0.005 an IOPS-Mo above 3,000 and 0.04 a MiB/s-Mo above 125.
- **Formula:**
  - now = GB × the volume's own GB rate + peak IOPS × its own IOPS rate (as R3b).
  - after = GB × gp3 GB + max(0, IOPS − 3,000) × gp3 IOPS + max(0, T − 125) × gp3 MiB/s,
    at the Region's list prices.
  - T is the most throughput io1 gives at that IOPS: min(500, IOPS × 0.25) up to 32,000 IOPS,
    and IOPS × 16 KiB above that.
  - gp3 keeps every IOPS and every MiB/s, so only the share of time the volume delivers its
    provisioned performance changes (99.9% to 99%; risk factor).
- **Fail closed** (say nothing when):
  - the volume is io2 or io2a: sub-millisecond latency and 99.999% durability are why they are
    bought, and the bill can't say whether they're needed;
  - a scanned volume has Multi-Attach on (an io1/io2 feature; confirm on the Multi-Attach page
    before building);
  - the volume is no longer billed.
- **Not a move:** M2 and R3 cover gp2 only, and R3b covers RDS.

### C2 `R17_dynamodb_standard_ia`: DynamoDB table whose storage costs more than its reads and writes

- **Reads** (AmazonDynamoDB, per table ARN): `TimedStorage-ByteHrs`, `ReadRequestUnits`,
  `WriteRequestUnits`, `ReadCapacityUnit-Hrs`, `WriteCapacityUnit-Hrs`,
  `ReplWriteRequestUnits` and `ReplWriteCapacityUnit-Hrs`. Any `IA-*` usage type means the
  table is already Standard-IA.
- **Sources:**
  - "Considerations when choosing a table class": "When storage exceeds 50% of the throughput
    (reads and writes) cost of a table using the DynamoDB Standard table class, the DynamoDB
    Standard-IA table class can help". It also says the table gets "the same performance,
    durability, and availability", needs no code change, stays usable during the background
    update, and allows "No more than two table class updates … in a 30-day trailing period".
  - Provisioned pricing page: reserved capacity is "Available only for … Standard table
    class", and the free tier's 25 WCUs and RCUs are for the Standard class.
- **Prices** (AmazonDynamoDB us-east-1, version 20261210175451), Standard → Standard-IA:
  - storage: 0.25 → 0.10 a GB-Mo;
  - on-demand writes: 0.625 → 0.78 per million;
  - on-demand reads: 0.125 → 0.155 per million;
  - WCU-hour: 0.00065 → 0.00081;
  - RCU-hour: 0.00013 → 0.00016.
- **Formula:**
  - now = the table's billed storage + reads and writes over 30 days.
  - after = each quantity × the Region's Standard-IA list price, with no free tier and no
    discount.
  - In us-east-1 the saving is about 0.6 × storage − 0.25 × throughput.
- **Fail closed** (say nothing when):
  - the table already has `IA-*` usage types;
  - the account and Region has any DynamoDB reserved capacity (it would stop applying);
  - storage was billed on fewer than 28 days.
- **Not a move:** M35 and M36 change the capacity mode. The table class is a separate setting
  with no performance change, so no answers are needed.

### C3 `R19_idle_kinesis_stream`: Kinesis data stream with nothing written for 30 days

- **Reads** (AmazonKinesis, per stream ARN):
  - provisioned mode: `Storage-ShardHour`, `Extended-ShardHour` and `PutRequestPayloadUnits`;
  - on-demand Standard mode: `OnDemand-StreamHour` and `OnDemand-BilledIncomingBytes`.
- **Source** (Kinesis Data Streams pricing): each shard is charged by the hour; a PUT payload
  unit is a 25 KB chunk; on-demand Standard streams pay a stream-hour plus a charge per GB in.
- **Prices** (AmazonKinesis us-east-1, version 20261210175517): 0.015 a shard-hour, 0.020 an
  extended shard-hour, 0.04 a stream-hour.
- **Formula:** monthly = hourly charges billed ÷ hours billed × 730.
- **Fail closed** (say nothing when):
  - anything was written in 30 days;
  - no write usage type is attributed to any stream on the bill;
  - long-term retention is billed (`LongTermRetention-ByteHrs`,
    `OnDemand-LongTermRetention-ByteHrs`), because old data is kept and may still be read;
  - any On-demand Advantage usage type appears (no stream-hour, an account minimum).
- **Risk:** a producer that runs less than once a month. With no writes for 30 days and no
  long-term retention, the stream holds no data.
- **Not a move:** no move covers Kinesis.

### C4 `R20_idle_client_vpn`: Client VPN endpoint nobody connected to for 30 days

- **Reads** (AmazonVPC, per endpoint): `ClientVPN-EndpointHours` (per subnet association) and
  `ClientVPN-ConnectionHours`.
- **Source** (Client VPN Administrator Guide, "Pricing for Client VPN"): "You are charged for
  each endpoint association and each VPN connection on an hourly basis."
- **Prices** (AmazonVPC us-east-1, version 20261214171413): 0.10 an association-hour, 0.05 a
  connection-hour.
- **Formula:** monthly = association-hour cost ÷ (days billed × 24) × 730.
- **Fail closed** (say nothing when):
  - any connection hour appears in 30 days;
  - no `ClientVPN-ConnectionHours` line is attributed to an endpoint anywhere on the bill.
- **How to do it:** remove the subnet associations. The endpoint and its settings stay, and
  associating again restores access.
- **Risk:** emergency access that is rarely used.
- **Not a move:** no move covers Client VPN.

### C5 `R21_idle_resolver_endpoint`: Route 53 Resolver endpoint with no queries

- **Reads** (AmazonRoute53, per Resolver endpoint): `ResolverNetworkInterface` (and
  `-SecurityEnabled`) and `DNS-Queries`.
- **Source** (Route 53 pricing): 0.125 per ENI per hour and 0.40 per million queries. An
  endpoint "requires two or more IP addresses", so it costs at least USD 182.50 a month in
  us-east-1 (Price List AmazonRoute53, version 20261210175529).
- **Formula:** monthly = ENI-hour cost ÷ (days × 24) × 730.
- **Fail closed** (say nothing when):
  - any query appears in 30 days;
  - no `DNS-Queries` line is attributed to an endpoint on the bill. Of the six, this
    attribution is the least certain: check it on a recorded bill first.
- **Risk:** forwarding that is only used during a failover.
- **Not a move:** no move covers Route 53.

### C6 `R22_unused_capacity_reservation`: On-Demand Capacity Reservation never used in 30 days

- **Reads** (AmazonEC2, per reservation): `UnusedBox:<type>` and `Reservation:<type>`, with the
  CUR 2.0 column `capacity_reservation_capacity_reservation_status` (Reserved, Used, Unused).
- **Source** (EC2 "Capacity Reservation pricing and billing"):
  - charged at the On-Demand rate "whether you run instances in reserved capacity or not";
  - idle capacity is billed as `UnusedBox` with status Unused;
  - billed per second;
  - Savings Plans and Regional RIs discount it.
- **Price List:** AmazonEC2 version 20261224172308 has `UnusedBox:<type>` rows.
- **Formula:**
  - monthly = UnusedBox cost ÷ hours billed × 730, only when the reservation was unused for
    every reserved hour of every day.
  - A partly used reservation is not resized, because the daily bill hides hourly peaks.
- **Fail closed** (say nothing when):
  - any hour was used;
  - the status is Cancelling;
  - the lines are future-dated or Capacity Blocks;
  - the status column is missing.
- **Needs:**
  - the loader must keep the status column, which is an ingestion change and possibly a
    migration;
  - R8 must net it (unused reservations count as Savings Plan eligible).
- **Risk:** capacity held on purpose for a failover or a launch spike (20).
- **Not a move:** no move covers Capacity Reservations.

### C7 (conditional) `R16_lambda_provisioned_idle`, never-used case only

- **Reads** (AWSLambda, per function): `Lambda-Provisioned-Concurrency[-ARM]` (configured) and
  `Lambda-Provisioned-GB-Second[-ARM]` (work run on it).
- **Prices** (us-east-1, version 20261210235912): 0.0000041667 and 0.0000097222 a GB-second.
- **Proof from the bill:** configured GB-seconds were billed, and zero GB-seconds ran on them
  in 30 days. Saving = the configured charge.
- **Conditions:** M21 must skip these functions (a move never repeats a rule), and R8 must net
  them. Any use at all stays with M21.

### Rejected so far (beyond "Left out" above)

| Idea | Reason |
|---|---|
| EBS io2/io2a → gp3 | Gives up sub-ms latency and 99.999% durability; the bill can't say whether they're needed |
| EBS io2 → io2a, gp3 → gp3a | Billed on used storage, which is not on the bill: the saving can't be bounded |
| EBS gp3 IOPS/throughput above baseline | The bill shows what is provisioned, not what is used (a metric) |
| EBS snapshot archive tier, Fast Snapshot Restore | Restores and launches that rely on them are not on the bill |
| CloudTrail paid copies (`PaidEventsRecorded`) | The bill proves a second copy is paid but not which trail, or whether a team reads it |
| CloudWatch Logs retention / Infrequent Access class | The data's age and the features in use are not on the bill; retention is a compliance choice |
| EFS lifecycle to IA; EFS provisioned throughput | The access pattern and throughput used are metrics |
| Transit Gateway attachment with no bytes | Data processing is billed to the sending attachment, so no bytes on one doesn't mean no traffic |
| Network Firewall endpoint with no traffic | No traffic can mean routes bypass it; removing a security control is not a cost call |
| Site-to-Site VPN with no traffic | Its traffic isn't on the bill per connection |
| Idle ElastiCache, OpenSearch, Redshift, SageMaker endpoints | The bill shows hours, not use |
| RDS previous-generation classes | The class change restarts the database: needs the down-time answer (as M4) |
| Zonal RI unused → Regional scope | Needs RI fee columns the loader drops; losing the capacity reservation needs an answer |
| Classic Load Balancer → ALB | ALB capacity units can't be priced from a Classic bill |
| CloudFront price class | Changes latency for users: needs answers |
| Public IPv4 in use | Needs a design change; idle addresses are R2 |
| KMS keys with no requests | Deleting a key can make data unreadable |
| Secrets Manager secrets, Route 53 hosted zones unused | Under USD 1 a month each, and rarely used |
| EKS cluster with no nodes | Needs tags or split cost data; EKS is "basic visibility" only (M22) |
| DynamoDB on-demand ↔ provisioned | M35, M36 |
| RDS Multi-AZ on non-production | Stays with M12/M8: a tag doesn't prove the down-time answer |

### Sources for the candidates and the second set (all read 25 Dec 2026)

- **Built rules, added when building:**
  - EC2 API Volume (`multiAttachEnabled`, `iops`): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Volume.html
  - Modify a volume using Elastic Volumes ("There is no charge to modify the configuration of
    a volume"; up to four modifications in 24 hours; Multi-Attach volumes change only between
    io1, io2 and io2a): https://docs.aws.amazon.com/ebs/latest/userguide/ebs-modify-volume.html
  - AWS Lambda pricing (provisioned concurrency billed from enabling to disabling, rounded up
    to five minutes; provisioned duration): https://aws.amazon.com/lambda/pricing/
  - Configuring provisioned concurrency (set on a version or alias; initialization billed):
    https://docs.aws.amazon.com/lambda/latest/dg/provisioned-concurrency.html
  - ListProvisionedConcurrencyConfigs and DeleteProvisionedConcurrencyConfig (FunctionName,
    Qualifier, RequestedProvisionedConcurrentExecutions):
    https://docs.aws.amazon.com/lambda/latest/api/API_ListProvisionedConcurrencyConfigs.html,
    https://docs.aws.amazon.com/lambda/latest/api/API_DeleteProvisionedConcurrencyConfig.html
  - Savings Plans, supported services ("Compute Savings Plans apply to usage across Amazon
    EC2, AWS Lambda, and AWS Fargate"): https://docs.aws.amazon.com/savingsplans/latest/userguide/sp-services.html
  - CUR line item columns (resource identifier per service: "Lambda function name"):
    https://docs.aws.amazon.com/cur/latest/userguide/Lineitem-columns.html

- **EBS:**
  - Provisioned IOPS SSD volumes: https://docs.aws.amazon.com/ebs/latest/userguide/provisioned-iops.html
  - General Purpose SSD volumes: https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html
- **DynamoDB:**
  - Considerations when choosing a table class: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/WorkingWithTables.tableclasses.html
  - Provisioned capacity pricing: https://aws.amazon.com/dynamodb/pricing/provisioned/
- **Kinesis:** Kinesis Data Streams pricing: https://aws.amazon.com/kinesis/data-streams/pricing/
- **Client VPN:**
  - What is AWS Client VPN (Pricing): https://docs.aws.amazon.com/vpn/latest/clientvpn-admin/what-is.html
  - AWS VPN pricing: https://aws.amazon.com/vpn/pricing/
- **Route 53:** Route 53 pricing: https://aws.amazon.com/route53/pricing/
- **EC2:** Capacity Reservation pricing and billing: https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-pricing-billing.html
- **CloudTrail:** CloudTrail pricing: https://aws.amazon.com/cloudtrail/pricing/
- **Price List bulk API, us-east-1:**
  - AmazonEC2 20261224172308;
  - AmazonDynamoDB 20261210175451;
  - AmazonKinesis 20261210175517;
  - AmazonVPC 20261214171413;
  - AmazonRoute53 20261210175529;
  - AWSCloudTrail 20261210175351;
  - AWSLambda 20261210235912.

## Rule changes are not the customer's fix (RULE-FIX-VERIFY, 31 Dec 2026)

Verification read "the rule no longer finds it" as the fix: an open recommendation of a rule
without a check of its own (R6b, R7, R8, and the GCP, Azure and DigitalOcean rules) went to
`verified` and was credited its estimate; the others went to `resolved_externally`. When we
change a rule (a threshold, a filter, the bill window), the rows the changed rule withdraws
were never touched by the customer, yet they would count as realised savings and as "fixed"
lines in the monthly report. The FinOps Framework asks that the "actual impact of completed
optimization activities" be measured "against initial estimates"; a change on our side is
not a completed activity of the customer's. AWS Trusted Advisor likewise keeps "resolved" for
a step the customer takes and records why a recommendation stops applying apart from that.

Decision:

1. One version per rule, set in one place: `RuleSpec.version` in the registry
   (`registry.rule_versions()`). `Candidate` has no version field; the engine stamps the
   registry's version on every stored row (`engine._row`), and a candidate with a rule ID the
   registry does not know fails the run (`UnregisteredRuleError`). A test reads every
   `Candidate(...)` in the source and checks its rule ID is registered and that no emit site
   sets a version.
2. A row's rule changed when its stored `rule_version` is not its rule's current version
   (older: the rule was fixed since; newer: the code was rolled back), the rule is no longer
   registered, or the row was stored by another version of the shared engine path
   (`engine_version`, stored on every row since migration 0009, against
   `registry.ENGINE_VERSION`; review of #269, round 1: S2) (`Item.rule_changed`).
3. Open, rule changed, no longer found: the evidence decides, as for any row. The resource
   gone, or seen gone by the rule's own check (a server terminated but still listed):
   `resolved_externally`, as with the rule unchanged (review round 1: N1). The rule's own
   check sees the change (gp3, stopped, new type)
   or the bill shows the charge stopped on two full days: `verified`. Nothing of that:
   `expired` with check `rule_changed`. It is not done, not a saving and not a "fixed" line,
   and the analysis run reopens it, stamped with the new version, if the changed rule finds it
   again, forgetting its old check as a reopen by hand does (decision 4). The brief asked for
   "never verified"; a fix the scan or the bill shows is real
   whoever changed the rule, so only the rule's silence is ignored.
4. Marked done, rule changed: the check runs as if the rule still found it, so
   `rule_no_longer_applies` can never be the reason. Verified only from the resource gone, the
   rule's own check or the bill. A rule with a check of its own or a bill check: otherwise
   `not_verified` after 72 hours, as any fix the scans do not show, and a later scan or bill
   day can still verify it. A rule without one (R6b, R7, R8 and the GCP, Azure and
   DigitalOcean rules) cannot confirm the fix at all: R6b and R8 have no resource to watch,
   the others only a removal. As first built, such a row stayed `not_verified` for good and
   told the customer "it is verified as soon as a scan sees it" (review of #269, round 1: S1).
   Now, once the latest run no longer finds it, it is `not_verified` after 72 hours with the
   check `rule_changed` and its own words ("the rule cannot confirm the change, and it is not
   counted as a saving. It expires 10 days after it was marked done."), and `expired` 10 days
   after it was marked done (`RULE_CHANGED_FOR`, the 72 hours and the 7 days
   `GROWTH_READ_FOR` already waits for late evidence), unless the resource is removed first.
   The expired note says it plainly: "Cloudoptics changed how it checks for this and could
   not confirm the change within 10 days. It is not counted in your savings and will not be
   credited later." (review round 2: n-r1-3). Never credited; the analysis reopens it if the
   changed rule finds it again.
   - Only a row the latest run did not find moves on `rule_changed` (`Item.stale`; review
     round 2: S-r1-1). The daily check (`jobs.run`, 06:23 UTC) has no run of its own, so for
     the rows whose rule changed it reads the workspace's newest run stored (`NEWEST_RUN`: the
     highest `generation_id`, as each run stamps every row it finds). A row that run still
     found was found by the old version, which shows nothing about the new one, so it waits
     for a run under the new version. As built in round 1, the daily check read every row of a bumped rule as no
     longer found. So after a deploy and before the next run, or for good in a workspace
     whose connection failed (it gets daily checks but no runs), a done row 10 days old
     ended `expired` while the rule still found it, and the next run opened it again. A run
     that finds nothing leaves an older newest run, so its rows read as still found: never
     an early end, though a done row's check can then read `unchanged` in the daily check
     and `rule_changed` after a run, until a run finds something again (no table records a
     workspace's runs; one would need a migration).
   - The daily check leaves the rows of unchanged rules to the runs, as before round 2: the
     run that no longer finds one closes it by its own check (review round 3: S-r2-1). Round
     2 read the newest run for every row, and a run took its generation from the worker's
     clock (`time.time()`), so a run stored by a worker whose clock ran ahead stayed the
     newest run after later ones. The daily check then read every row the later run found as
     no longer found: in the reviewer's probe (one run 60 seconds ahead, a resource deleted,
     the next run on a right clock) it verified an R7 row that run had just found, crediting
     $5.10 a month (a verified row is never opened again), and closed 10 others as resolved
     outside Cloudoptics. Two changes, both made: a run now stores at the greater of the clock
     and `NEWEST_RUN` + 1, read in its own transaction, so a later run always has the higher
     generation whatever the clock (this also lets that run's own check see the rows it did
     not find, which a lower generation hid); and the daily check uses the newest run only
     where it is needed, the rows whose rule changed. After a clock that ran ahead, the
     generation stays a step above the last one until the clock catches up: it is an order,
     and nothing reads it as a time.
   - One workspace's runs and daily checks are one at a time, held in the database (review
     round 3 re-verify: n-r3-1). The job's run lock (`analysis.jobs.defer_analysis`, shared
     with the daily check) keeps them apart, except a stalled job: a job whose worker sent no
     heartbeat for 120 seconds is queued again (`platform.jobs.recover_stalled_jobs`), and if
     that worker still runs, two runs could read the newest run before either stored and
     store the same generation. So `run_analysis` takes a transaction-level advisory lock on
     the workspace (`verification.lock_workspace`:
     `pg_advisory_xact_lock(hashtextextended('recommendations:<tenant>', 0))`, the key scheme
     every advisory lock here uses, in a namespace no other lock uses) at the start of its
     transaction, before it reads `NEWEST_RUN`; a second run waits for the first to commit and
     stores above it. `verify` takes the same lock, so a daily check started during a run
     waits for it: the daily check writes the statuses a run reads (the upsert reopens by
     status; the run's own check moves rows). The lock is the first lock each transaction
     takes, so a transaction waits for it holding nothing and it is in no deadlock; the run's
     own `verify` takes it again in the same session at once; it ends with the transaction
     (PostgreSQL 16 §13.3.5, read 1 Jan 2027). A run waiting for it is bounded by the job's
     deadline (`platform.jobs`, 15 minutes by default). This also covers the inline mode of
     local runs and tests, which has no run lock.
   - A row the run opens again forgets its earlier mark, check and saving (`done_at`, the
     baseline, `verification`, `verified_at`, the change date and the realised saving), as a
     reopen by hand does (`routes.SET_STATUS`; review round 2: S-r1-2). It kept them, so when
     it later closed, the close was dated from the old mark and the realised saving read
     bill days when the resource still ran.

   An end after a time was chosen over an end when the
   customer marks it done again: a second click carries no evidence, so it either credits the
   claim alone (the credit this change removes) or does nothing, and a customer who never
   clicks would leave the row stuck (defect shape 9, a stay rule with no exit). Own evidence
   for these rules is a follow-up (OWN-CHECKS: a bill check for R6b, the schedule tag for R7,
   a purchased plan for R8), after which a bump no longer strands a real fix.
   **Amended 1 Jan 2027 (OWN-CHECKS):** R6b, R7 and R8 now have checks of their own (section
   "Own checks and the workspace's settings"), so a row of theirs marked done under a changed
   rule waits, `not_verified`, for its check to see the fix and is credited then, with words
   that say so; it no longer ends `expired` at 10 days. The 10-day end and the
   `DONE_EXPIRED_SAID` words now apply to the rules still without one: the GCP, Azure and
   DigitalOcean rules.
5. A CI guard (`apps/api/tests/test_rule_versions.py`) fails with "bump the rule version" when
   the code that decides what a rule finds changes under the same version.
   `apps/api/tests/data/rule_digests.json` keeps each rule's version and a digest of that
   code (`apps/api/tests/rule_digests.py`): the rule function and every function, class,
   method and constant of `cloudoptics` it reaches, the settings it reads (with their
   defaults), the `PriceBook` methods it calls and the loader behind each context input it
   reads. Wording does not count: docstrings, comments, annotations, the emitted candidate's
   fields other than `rule_id` and `resource`, and the locals only those fields read. A digest
   of the rule function alone was rejected: it fails on every title or fix-step edit, and it
   misses the helpers, loaders and setting defaults that decide most findings (the R6b change
   of #224 is in `_window` and `newest_days`, not in `extended_support`). A version computed
   at run time from the digest was rejected too: every refactor of a shared helper would
   expire real fixes without anyone deciding it. A false alarm costs a bump, or
   `--same-version "<rule>" --reason "<why>"`, which writes the reason into the recorded file
   so the diff carries a claim a reviewer can reject (review round 1: N3). A function's
   parameters and locals are read by where they are bound, not by name, so a rename is not a
   change (the reviewer's GM8 and GM12 no longer fire). Two more entries, from review round 1:
   - `engine` (S2): the shared path, from `engine.run_analysis`: the resources read
     (`_load`), those the workspace ignores and the rules it runs (`evaluate`), the
     fingerprint that keys a row (`Scored.fingerprint`), the upsert, and which row is primary
     (`score`, `store`). A change there withdraws rows of every rule at unchanged rule
     versions (a fingerprint change re-keys every row), so it must bump
     `registry.ENGINE_VERSION`: CI fails with "bump the engine version" otherwise, and
     decision 2 then reads every row the next run does not find as `rule_changed`. Not in it:
     the rules (each has its own entry), verification, and the loaders the rules' entries
     already cover (`ENGINE_LEAVES` in `rule_digests.py` gives the reason for each). Rounds 2
     and 3 recorded it at the same version, with the reason in the file: the upsert's reopen
     forgets more columns (decision 4, S-r1-2), and a run's generation is above the newest
     stored (decision 4, S-r2-1). Neither changes a finding, key or status.
   - R8 (S3): it sizes the plan from the bill less the savings of the open R4-R7 and R16
     recommendations (`commitments.service.netted_savings`, primaries only), so how those
     rules size a saving decides what R8 finds. AWS Cost Optimization Hub does the same ("stopping an
     idle EC2 instance reduces the amount you can save through purchasing Savings Plans").
     R8's entry also follows the rules `NETTED_RULES` names, keeping the candidate fields
     that set a saving and which row is primary (costs, confidence, effort, risk factors).
     That is smaller than an R8 check for a purchased plan (a new commitments read), which
     OWN-CHECKS would add.

   Limit (N5): the settings, the price book and the context are followed by the name they are
   read through (`settings.X`, `prices.X`, `ctx.X`), not by type. A test keeps every
   parameter and class field of those types named so (`rule_digests.misnamed`); a local alias
   (`s = ctx.settings`) is not followed and no test finds it.
6. Versions bumped here, from the history of each rule's code since migration 0009 (which
   added `rule_version`): R6b to 2 (#224: each account's window ends on its own newest bill
   day, which can stop finding a cluster) and R8 to 2 (#235: open R16 savings are netted,
   which can shrink the plan below the minimum). R10 was already bumped in #75 and #224. R1 and
   R2 changed in #41 only to find more (flagged from the first scan; the load balancer age
   skip removed), which withdraws nothing, so they keep version 1. R3 to R7, R3b, R3c, R14 to
   R22 and the GCP, Azure and DigitalOcean rules have not changed what they find since they
   were added (the R7 pattern moved to the `regex` engine with a timeout in #83: the same
   matches, except a pattern that times out). The digest itself, computed at older main
   commits by the reviewer of round 1 (N2), also changed without a bump at #235 (8499aa79)
   for R10, R14, R15 and R3b (`load_billing` reads more services and the `covered` column)
   and at #242 for R8 (`fx.service._LATEST`, which money view a quote is shown in). Checked:
   none changes what those rules find (the extra lines are other usage types, each account's
   end day comes from `bill_ends`, and the FX view changes the displayed currency only), so
   they keep their versions.
7. What a bump costs: in the first analysis run after the deploy, a row of that rule the
   customer did fix, whose resource still exists and whose fix neither the rule's own check
   nor the bill can see, expires instead of being verified. That under-counts savings; the
   old behaviour over-counted them. A row of such a rule marked done before the deploy and
   fixed in that window ends `expired` 10 days after it was marked done, once a run under the
   new version no longer finds it (decision 4). An `ENGINE_VERSION` bump costs the same for
   every rule. Rows the new version still finds cost nothing: the first run stamps them. Staging ran #224 and #235 before
   this change, so rows R6b and R8 withdrew there were already credited; this change does
   not go back over them.
8. Not covered: a rule that stops finding a row at an unchanged version, for a reason other
   than a fix. A rule without a check of its own (R6b, R7_schedule_ec2/rds, R8, GCP1-7,
   AZ1-5, DO1-5) is still `verified` and credited its estimate then; R1 to R6 go
   `resolved_externally`, credited only from the bills (review round 1, "outside this PR").
   The causes seen: a metrics gap (`schedule.running_share` is None when a day was not
   pulled, so R7 stops finding), R4 taking the server over (`schedule._idle`), R8's advice not
   `ok` (bill lag), and the workspace's own setting change. `suppressed` covers a rule turned
   off and the ignore tag only; a changed idle threshold, idle days, non-production pattern or
   tag keys, or schedule hours withdraws rows the same way. Follow-ups: OWN-CHECKS (evidence
   of its own for each of those rules, so silence is never credited) and SETTINGS-VERSION
   (docs/11b §3.5 plans a settings version stored with each recommendation; it is not built;
   a settings fingerprint per row, compared as the rule version is, would close it).
   **Amended 1 Jan 2027:** both follow-ups are built (next section). R6b, R7 and R8 are no
   longer credited for silence: each is verified only from its own evidence. A change to a
   setting a rule reads is read as a rule change. Still not covered: the GCP, Azure and
   DigitalOcean rules, whose rows a rule stops finding at an unchanged version and unchanged
   settings (a metrics gap, say) are still `verified` and credited; and R1 to R6, which go
   `resolved_externally`, credited only from the bills.

Sources for this section, all read 31 Dec 2026:

- FinOps Foundation, Workload Optimization ("measure the actual impact of completed
  optimization activities against initial estimates"; "analysis of actual versus estimated
  impact performed regularly"):
  https://www.finops.org/framework/capabilities/workload-optimization/
- FinOps Foundation, FinOps Terminology & Definitions ("Savings", "Cost Avoidance"):
  https://www.finops.org/resource/terminology/
- AWS Cost Optimization Hub FAQs ("estimated monthly savings is a quick approximation of
  future savings potential"; "The actual savings you will realize is dependent on your AWS
  usage patterns"): https://aws.amazon.com/aws-cost-management/cost-optimization-hub/faqs/
- AWS Cost Optimization Hub, cost efficiency (a remaining-potential metric refreshed daily,
  not a measure of savings made):
  https://docs.aws.amazon.com/cost-management/latest/userguide/coh-cost-efficiency.html
- AWS Trusted Advisor Priority (a recommendation is resolved by the customer's action;
  dismissed when acknowledged but not addressed):
  https://docs.aws.amazon.com/awssupport/latest/user/trusted-advisor-priority.html
- AWS Trusted Advisor API, UpdateRecommendationLifecycle (lifecycle stages `pending_response`,
  `in_progress`, `dismissed`, `resolved`, with a reason code such as `not_applicable`; read
  again 1 Jan 2027: the same values, and no stage for a recommendation the service itself
  stopped making): https://docs.aws.amazon.com/trustedadvisor/latest/APIReference/API_UpdateRecommendationLifecycle.html
- AWS Cost Optimization Hub, cost efficiency, read 1 Jan 2027 (review round 1: S3): "stopping
  an idle EC2 instance reduces the amount you can save through purchasing Savings Plans. Cost
  Optimization Hub proportionally reduces the estimated savings for Savings Plans
  recommendations based on the costs of idle EC2 instances that can be stopped":
  https://docs.aws.amazon.com/cost-management/latest/userguide/coh-cost-efficiency.html

## Own checks and the workspace's settings (OWN-CHECKS, SETTINGS-FINGERPRINT, 1 Jan 2027)

Two gaps decision 8 left: R6b, R7 and R8 had no check of their own, so the rule no longer
finding a row was read as the customer's fix and credited; and the workspace's own setting
change (a narrower non-production pattern, a higher idle threshold) withdrew rows the same
way, at unchanged rule versions. Each check returns verified, not yet, or couldn't check,
stores its evidence in the row's `verification` as the other checks do (`check`, `outcome`,
`checkedAt`, `estimateUsdMonth`), and an unread fact is "couldn't check", never a stop.

1. **R6b, from the bill.** A bill check as for R10 and the others (`bill_check`): no Extended
   Support line for the row's database or cluster on both of the account's two newest
   complete bill days (`newest_bill_days`, `complete_day`), both known (the account billed
   something in the Region that day), and none on the newest day, still filling. A line
   counts whatever its quantity. Lines are read from the row's own service (AmazonRDS, or
   AmazonEKS for a cluster: `BILLED_SERVICE` may now be read from the row) and matched on
   "extendedsupport" without case, as the rule finds them. AWS: the RDS charge "automatically
   stops" once the database is upgraded to a version in standard support or deleted; an EKS
   cluster rolled back onto extended support has "extended support charges resume". A
   partial newest day never counts as a stopped day. Open and no longer found while still
   billed: `expired`, as the other bill rules.
2. **R7, from the scan.** The fix is the tag the scheduler stack acts on: the exact key
   `cloudoptics:schedule` (EC2 and RDS tag keys are case-sensitive, and the stack reads this
   key only), with a value the stack reads, parsed as the stack parses it
   (`infra/cloudformation/scheduler/scheduler.py`; a test compares the two minute by minute
   over a week). Only a scan taken after the row opened (`first_detected_at`) counts: the
   scan the rule found it in, or an older one, is "couldn't check" (`not_scanned_since`),
   whatever it shows. A value the stack cannot read, or one that never stops the resource, is
   `schedule_tag_unreadable`. Credited the share of the week the schedule stops it
   (`cost_now` times that share, in `Decimal`, rounded once), at most the row's estimate.
   Another tool's `Schedule` tag or another case of the key: not this fix (`unchanged`).
   Open and no longer found without the tag: `resolved_externally`, as R1 to R6 (credited
   only from the bills).
3. **R8, from the commitments we read.** The fix: an active (`state`) Compute or EC2
   Instance Savings Plan, or EC2 Reserved Instance, that started after the row opened, listed
   by the newest read of the payer's commitments that did not fail (`sync_run`
   `commitments.refresh`; a plan no longer listed, returned or retired, is not read as held).
   A SageMaker or Database plan, an RDS reservation, a queued plan or one held from before do
   not count. Credited the row's estimate times the hourly commitment bought (a plan's
   `commitment`; a reservation's hourly charges plus its upfront fee over its term at 730
   hours a month) over the one advised, at most 1. Without such a purchase: if the newest read
   listed every account and Region (`error_code` NULL) and started after the row opened,
   `no_commitment_bought`; otherwise `commitments_not_read`. Open and no longer offered
   (`COMMITMENT_RULES`): `expired` with either, never credited, reopened if offered again
   (defect shape 41: an offer that vanished is not a purchase). The bill's Savings Plan and RI
   lines were considered: the stored daily rows (`cost_daily`, `cost_resource_daily`) keep
   the covered usage and fees (`commitment_kind`) but no plan ARN or start date, so they
   cannot tell a plan bought after the row from one held before; the commitments table can.
4. **The settings fingerprint.** Each row stores `settings_fingerprint` (migration 0100,
   nullable text, no backfill; row level security and grants are the table's): a digest of
   only the settings its rule reads, as the rule reads them (`verification.RULE_READS`:
   idle threshold and days for R4, R5 and the idle rules of the other clouds; for R7 those,
   the non-production pattern and tag keys, and whether its R4 rule is off; the ignore tag
   for the bill rules, which read it on the bill's tags). A test keeps `RULE_READS` equal to
   what the rule digest guard sees each rule read, so a rule that starts reading a setting
   fails CI until it is listed. The run stamps it each time the rule stores the row. A row
   whose fingerprint differs from the settings now is read as a rule change
   (`Item.settings_changed`, decision 3 and 4): evidence only; open, no longer found and no
   evidence → `expired` with check `settings_changed` and its own words; marked done under a
   rule without a check of its own → `not_verified`, then `expired` 10 days after it was
   marked done; a run that finds it again reopens it (the same upsert as decision 4). The
   daily check reads the newest run for these rows too, so a row the latest run still found
   waits for a run under the new settings. Whether a rule is off and the ignore tag on a
   scanned resource stay `suppressed`, as before. A rule reading no setting has no
   fingerprint (R8 nets the open R4-R7 rows, not settings, and checks the purchase itself).
   Schedule hours and the time zone set R7's tag value and saving, not what it finds, so a
   change to them is not a settings change. A row stored before the column (NULL) is decided
   exactly as before: no expiry on deploy; the next run that finds it stamps it.
5. **Words.** New check codes have words in `SAID`, and the web's `check-words.json` stays
   equal to them. A fix a check can still see is told it is credited once the check sees it
   (`NOT_VERIFIED_SAID`: `schedule_tag_unreadable`, `no_commitment_bought`,
   `commitments_not_read`); one nothing can confirm is told it will not be
   (`DONE_EXPIRED_SAID["settings_changed"]`; review of #269, round 2: n-r1-3). The app's JS
   grew by 279 bytes gzipped (306,630 to 306,909 of the 307,200-byte budget, not raised).
6. **Versions.** No rule's code changed, so no rule version moved. The engine entry of the
   digest guard was recorded at the same `ENGINE_VERSION` with the reason in the file: the run
   stores one more column; what is found, its key and its status are unchanged.

Left out: a Savings Plan the refresh does not list (one held in a member account, which
Cloudoptics sees only through Cost Explorer, without a start date) does not count; after a partial purchase
the next step of the ladder is not advised as a new row while the verified row stands (one row
per payer); `first_detected_at` is kept when a row reopens, so a purchase between the first
opening and a reopen still counts.

Sources for this section, all read 1 Jan 2027:

- Amazon RDS User Guide, "Amazon RDS Extended Support charges" ("automatically stops" when
  you upgrade to a version in standard support or delete the database):
  https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html
- Amazon EKS User Guide, Kubernetes versions on extended support ("If you roll back from a
  version under standard support to a version under extended support, extended support
  charges resume for that cluster"):
  https://docs.aws.amazon.com/eks/latest/userguide/kubernetes-versions-extended.html
- AWS Data Exports, CUR 2.0 line item columns (`SavingsPlanCoveredUsage`, `DiscountedUsage`,
  `RIFee`, `SavingsPlanRecurringFee`): https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
- AWS Data Exports, Savings Plans in the CUR: https://docs.aws.amazon.com/cur/latest/userguide/cur-sp.html
- Savings Plans API Reference, SavingsPlan (`state`: payment-pending, payment-failed, active,
  retired, queued, queued-deleted, pending-return, returned; `savingsPlanType`: Compute,
  EC2Instance, SageMaker, Database; `start`; `commitment`, hourly):
  https://docs.aws.amazon.com/savingsplans/latest/APIReference/API_SavingsPlan.html
- Amazon EC2 API Reference, ReservedInstances (`state`, `start`, `fixedPrice`,
  `usagePrice`): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_ReservedInstances.html
- Savings Plans User Guide, "How Savings Plans apply to your AWS usage" (active plans apply
  automatically; Reserved Instances first):
  https://docs.aws.amazon.com/savingsplans/latest/userguide/sp-applying.html
- Amazon EC2 User Guide, "Tag your Amazon EC2 resources" ("Tag keys and values are
  case-sensitive"): https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/Using_Tags.html
- Amazon RDS User Guide, "Tagging Amazon RDS resources" ("Tag keys are case-sensitive"; the
  value's characters exclude ";"): https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Tagging.html
- PostgreSQL 16, ALTER TABLE ("If no DEFAULT is specified, NULL is used. In neither case is a
  rewrite of the table required"): https://www.postgresql.org/docs/16/sql-altertable.html

## Consequences

- Ten new rule ids (four in 4c-1, six in 4c-2), switchable in Settings (`RULE_IDS`), with
  plain labels and evidence copy in the web app.
- The loader also reads EC2 (io1 volumes, capacity reservations), DynamoDB, Kinesis, Client
  VPN and Lambda provisioned concurrency lines, each pattern only for its own service, and
  the part of each line a Savings Plan or reservation covered.
- The inventory scan records `multiAttachEnabled` for EBS volumes.
- R8 nets open R16 savings (which can leave R8 a little high; "R16" above). M21 says nothing
  for a function whose bill shows provisioned concurrency and no provisioned duration.
- Ingestion keeps the CUR 2.0 capacity reservation status and type per resource and day
  (migration 0090, revising 0093: two text columns on `cost_resource_daily`; no backfill: rows loaded
  before it have none, and R22 says nothing for them until the month is loaded again).
- Verification checks the bill for each 4c-2 rule too (`CHECKS`, through #224's
  `bill_check`): "implemented" only when that rule's own charge is absent on both of the
  account's two newest complete days, both known, and not billed on the newest day, still
  filling; otherwise the row expires once the bill moves on (review of #235, round 2: B1).
- Reload bills compares the count of resource rows with a capacity reservation status and
  type, so a month loaded before migration 0090 is stored again when its export carries them
  (review of #240, N4). `MAPPING_VERSION` is not changed.
- The bill loader reads more usage types: the S3 pattern only for lines whose service is
  AmazonS3 (CloudWatch Logs and EFS also bill `TimedStorage-ByteHrs`), and the
  Intelligent-Tiering lines over 62 days instead of 30. Lines come in a fixed order (day,
  account, Region, resource, usage type).
- R10 changes behaviour (whole window), so its rule version goes from 2 to 3.
- Verification expires a bill-only row of R3b, R10, R14 or R15 that its rule no longer finds
  while the bill does not show the charge stopped on two full bill days (`expired`, reopened
  if found again).
- Each account's bill is read up to its own newest day (`billing.newest_bill_days`), in the
  rules, the bill loader and the verification. `billing._window` now returns each account's
  newest day, not one day for the workspace; R6b reads it too.
- The PRD's "8 to 10" is reached with eight rules counted. R16 and R22 are built but not
  counted: R16 until it is checked on a recorded export ("R16" above), R22 until R22-ENABLE
  ("R22" in the round 2 review below). 4c-1 stays partial until a recorded export is run.
- One migration (0090), no new table.

## Founder decisions

Answered with the coordinator's default (25 Dec 2026): a rule that overlaps a move stays with
the move (ADR-023 §6). It becomes a candidate only if the bill alone proves it, without the
four application questions.

1. Four rules ship for 4c-1 (partial). Building C1 to C6 next would reach 10.
2. Lambda idle provisioned concurrency stays with M21, except the never-used case (C7).
   Decided 25 Dec 2026: C7 is a rule, `R16_lambda_provisioned_idle`, built in the stacked
   4c-2 change with R8 netting; M21 defers to it.
3. RDS Multi-AZ on non-production databases stays with M12 and M8: a tag does not prove the
   down-time answer.
4. A recorded CUR export from the pilot tenant to run the rules on (the PRD's "real or
   recorded bills"); the current bills are generated by `tools/cur-fixture`.

## Sources

All read 25 Dec 2026, except where another date is given.

- Understanding your AWS billing and usage reports for Amazon S3 (usage-type table):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/aws-usage-report-understand.html
- Understanding and managing Amazon S3 storage classes (minimum durations, 128 KB minimum,
  retrieval fees, "Objects that are deleted, overwritten, or transitioned to a different
  storage class before 30 days will incur ... a pro-rated charge for the remainder";
  Intelligent-Tiering has no minimum duration, no minimum object size and no retrieval fee):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/storage-class-intro.html
- How S3 Intelligent-Tiering works (30 and 90 days without access; objects under 128 KB not
  monitored): https://docs.aws.amazon.com/AmazonS3/latest/userguide/intelligent-tiering-overview.html
- S3 Batch Operations, Copy objects (`S3PutObjectCopy`, objects up to 5 GB, the job runs in
  the destination Region): https://docs.aws.amazon.com/AmazonS3/latest/userguide/batch-ops-copy-object.html
- S3 Batch Operations, Creating a job (generated object list, its permissions, the report):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/batch-ops-create-job.html
- S3JobManifestGenerator (`SourceBucket`, `ExpectedBucketOwner`, `EnableManifestOutput`
  required, `ManifestOutputLocation`, `Filter`):
  https://docs.aws.amazon.com/AmazonS3/latest/API/API_control_S3JobManifestGenerator.html
- S3ManifestOutputLocation (`Bucket`, `ManifestFormat` `S3InventoryReport_CSV_20211130`,
  `ManifestPrefix`, `ExpectedManifestBucketOwner`):
  https://docs.aws.amazon.com/AmazonS3/latest/API/API_control_S3ManifestOutputLocation.html
- CreateJob (`ConfirmationRequired`): https://docs.aws.amazon.com/AmazonS3/latest/API/API_control_CreateJob.html
- JobDescriptor, read 26 Dec 2026 (`Manifest`: "The configuration information for the
  specified job's manifest object"; `GeneratedManifestDescriptor`: "details about the job's
  generated manifest"): https://docs.aws.amazon.com/AmazonS3/latest/API/API_control_JobDescriptor.html
- S3GeneratedManifestDescriptor, read 26 Dec 2026 ("Batch Operations jobs created with a
  ManifestGenerator populate details of this descriptor after execution of the
  ManifestGenerator"; `Format`, and `Location`, a JobManifestLocation with `ObjectArn`):
  https://docs.aws.amazon.com/AmazonS3/latest/API/API_control_S3GeneratedManifestDescriptor.html
- S3 Batch Operations job statuses ("the job remains in a suspended state until you confirm
  the job by setting its status to `Ready`"; `update-job-status --requested-job-status
  Ready`; a job Suspended for over 30 days fails):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/batch-ops-job-status.html
- Granting permissions for Batch Operations (the Copy example policy; KMS keys):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/batch-ops-iam-role-policies.html
- GetBucketVersioning (Status Enabled or Suspended; none for a bucket never versioned):
  https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetBucketVersioning.html
- Data Exports, Understanding export delivery ("For CUR 2.0, this occurs at least once a
  day. The current billing period (partition) is refreshed until the billing period ends"):
  https://docs.aws.amazon.com/cur/latest/userguide/dataexports-export-delivery.html
- JobManifestGeneratorFilter (`MatchAnyStorageClass` with STANDARD_IA, ONEZONE_IA,
  GLACIER_IR, INTELLIGENT_TIERING; `ObjectSizeGreaterThanBytes`):
  https://docs.aws.amazon.com/AmazonS3/latest/API/API_control_JobManifestGeneratorFilter.html
- Amazon S3 pricing (Batch Operations per job, per object, per object listed):
  https://aws.amazon.com/s3/pricing/
- VpcEndpoint (EC2 API; `requesterManaged`: "Indicates whether the endpoint is being managed
  by its service"): https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_VpcEndpoint.html
- Amazon RDS DB instance storage (gp3 baselines by engine and size, io1/io2/gp3 latency,
  storage changes): https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html
- ValidDBInstanceModificationsMessage (RDS API):
  https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_ValidDBInstanceModificationsMessage.html
- Understand codes for Amazon VPC in billing and usage reports (VpcEndpoint-Hours,
  VpcEndpoint-Bytes, GWLBE): https://docs.aws.amazon.com/vpc/latest/userguide/vpc-billing-usage-reports.html
- AWS PrivateLink pricing (per endpoint per AZ hour, per GB processed):
  https://aws.amazon.com/privatelink/pricing/
- AWS Region billing codes:
  https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-region-billing-codes.html
- CUR 2.0 line item columns (`line_item_resource_id`, `line_item_line_item_type`,
  `line_item_usage_amount`): https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
- AWS Price List, AmazonEC2 offer for eu-west-2, version 20261222000154 (recorded in
  `tests/fixtures/pricing/price_list_eu_west_2_other.json`): NAT gateway usage types
  (`NatGateway-Bytes`, product family NAT Gateway) have service code AmazonEC2, the product
  code the verification reads NAT gateway hours under.
- AWS Price List bulk API offers (`offers/v1.0/aws/<offer>/current/<region>/index.csv`), every
  Region: AmazonS3 version 20261214230727 (published 2026-12-14T23:07:27Z; storage,
  retrieval, requests and Batch Operations), AmazonRDS version
  20261218175724 (2026-12-18T17:57:24Z), AmazonVPC us-east-1 version 20261214171413
  (2026-12-14T17:14:13Z).
- Alembic, Runtime Objects, `MigrationContext.autocommit_block`, read 30 Dec 2026 ("This
  special directive is intended to support the occasional database DDL or system operation
  that specifically has to be run outside of any kind of transaction block"):
  https://alembic.sqlalchemy.org/en/latest/api/runtime.html
- PostgreSQL 16, CREATE INDEX, Building Indexes Concurrently, read 30 Dec 2026 ("If a problem
  arises while scanning the table ... the CREATE INDEX command will fail but leave behind an
  "invalid" index"; "The recommended recovery method in such cases is to drop the index and
  try again to perform CREATE INDEX CONCURRENTLY"):
  https://www.postgresql.org/docs/16/sql-createindex.html
- PostgreSQL 16, WITH Queries, Recursive Queries, read 30 Dec 2026 ("Using RECURSIVE, a WITH
  query can refer to its own output"): https://www.postgresql.org/docs/16/queries-with.html
