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
  day.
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
| Verification | `CHECKS` for R3c (`ebs_gp3_billed`: no io1 IOPS charge and the gp3 volume billed), R17 (`dynamodb_ia_billed`: no Standard storage and Standard-IA storage billed), R19, R20, R22 and R16 (their own charge not billed). Each is "implemented" only when that charge stopped on the newest complete bill day; otherwise the row expires | `test_the_bill_shows_whether_each_fix_was_made`, `test_from_the_stored_bill_to_the_api` |

**Open: R22 needs the export option.** The CUR 2.0 capacity reservation columns are filled only
in exports with the table configuration `INCLUDE_CAPACITY_RESERVATION_DATA` set to TRUE ("This
configuration only adds data in the new columns starting November 1, 2025"). The export the
access template creates (`infra/cloudformation/cloudoptics-access.yaml`, `billing-role.yaml`)
sets only `INCLUDE_RESOURCES` and `TIME_GRANULARITY`, so R22 says nothing for any tenant until
the template sets it and the tenant updates the stack. Changing the template is outside this
change.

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
  (migration 0090, revising 0087: two text columns on `cost_resource_daily`; no backfill: rows loaded
  before it have none, and R22 says nothing for them until the month is loaded again).
- Verification checks the bill for each 4c-2 rule too (`CHECKS`): "implemented" only when
  that rule's own charge has stopped, otherwise the row expires once the bill moves on.
- The bill loader reads more usage types: the S3 pattern only for lines whose service is
  AmazonS3 (CloudWatch Logs and EFS also bill `TimedStorage-ByteHrs`), and the
  Intelligent-Tiering lines over 62 days instead of 30. Lines come in a fixed order (day,
  account, Region, resource, usage type).
- R10 changes behaviour (whole window), so its rule version goes from 2 to 3.
- Verification expires a bill-only row of R3b, R10, R14 or R15 that its rule no longer finds
  while the bill still shows the charge (`expired`, reopened if found again).
- The PRD's "8 to 10" is reached with nine rules counted: R16 is built but counted only
  after it is checked on a recorded export ("R16" above). 4c-1 stays partial until a
  recorded export is run.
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

All read 25 Dec 2026.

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
- AWS Price List bulk API offers (`offers/v1.0/aws/<offer>/current/<region>/index.csv`), every
  Region: AmazonS3 version 20261214230727 (published 2026-12-14T23:07:27Z; storage,
  retrieval, requests and Batch Operations), AmazonRDS version
  20261218175724 (2026-12-18T17:57:24Z), AmazonVPC us-east-1 version 20261214171413
  (2026-12-14T17:14:13Z).
