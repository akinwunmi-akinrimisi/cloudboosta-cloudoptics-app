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
| `R16_lambda_provisioned_idle` | Lambda provisioned concurrency paid for but mostly unused | Overlaps M21 (built), which uses metrics and answers; and R8 counts Lambda provisioned concurrency as Savings Plan eligible, so it would need R8 netting |
| `R18_rds_multi_az_nonprod` | Multi-AZ on a database tagged non-production | Sits next to M12 (the opposite direction) and M8 (schedules); needs the answers |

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

## Consequences

- Four new rule ids, switchable in Settings (`RULE_IDS`), with plain labels and evidence copy
  in the web app.
- The bill loader reads more usage types: the S3 pattern only for lines whose service is
  AmazonS3 (CloudWatch Logs and EFS also bill `TimedStorage-ByteHrs`), and the
  Intelligent-Tiering lines over 62 days instead of 30. Lines come in a fixed order (day,
  account, Region, resource, usage type).
- R10 changes behaviour (whole window), so its rule version goes from 2 to 3.
- Verification expires a bill-only row of R3b, R10, R14 or R15 that its rule no longer finds
  while the bill still shows the charge (`expired`, reopened if found again).
- Each account's bill is read up to its own newest day (`billing.newest_bill_days`), in the
  rules, the bill loader and the verification. `billing._window` now returns each account's
  newest day, not one day for the workspace; R6b reads it too.
- The PRD's "8 to 10" is not reached: after the split with the moves, four rules have a
  saving the bill alone supports. This is a founder decision (below).
- No migration, no new table.

## Founder decisions

1. Accept four rules for 4c-1 (partial), or ask for the "check with moves" ones too.
2. Lambda idle provisioned concurrency: as a rule (bill-only, overlapping M21 and needing R8
   netting) or only as M21. Decided 25 Dec 2026: a rule, `R16_lambda_provisioned_idle`,
   built in the stacked 4c-2 change with R8 netting; M21 defers to it.
3. RDS Multi-AZ on non-production databases: as a rule, or only through the moves.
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
