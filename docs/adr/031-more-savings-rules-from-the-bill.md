# ADR-031: More savings rules from the bill (PRD v2 4c-RULES)

- Status: Proposed (25 Dec 2026). A planning draft of this ADR was pushed first so the cost
  map moves work (branch `costmap-moves-m1-m12`) could check it for overlap.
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

### R14_s3_ia_reads: S3 data read or deleted too often for its infrequent-access class

- Detects: a bucket in S3 Standard-IA, One Zone-IA or Glacier Instant Retrieval whose
  retrieval and early-delete fees make it cost more than S3 Standard would.
- Reads (service `AmazonS3`, per bucket = `line_item_resource_id`):
  `TimedStorage-{SIA,ZIA,GIR}-ByteHrs`, `TimedStorage-{SIA,ZIA,GIR}-SmObjects`,
  `Retrieval-{SIA,ZIA,GIR}`, `EarlyDelete-{SIA,ZIA,GIR}[-SmObjects]`, and every bucket's
  `TimedStorage-ByteHrs` for the account and Region's own S3 Standard rate.
- Formula: now = class storage + retrieval + early-delete fees; after = the class's GB-months
  × the account and Region's S3 Standard rate (Σ cost / Σ GB-months of Standard storage).
  Saving = now − after, recommended when ≥ USD 1.00.
- Why it holds (S3 storage classes page): Standard has no minimum storage duration, no
  minimum billable object size and no retrieval fee; the infrequent-access classes have a
  30-day (90 for Glacier IR) minimum, a 128 KB minimum and per-GB retrieval fees.
- Conservative assumptions: the small-object GB-months (objects under 128 KB billed as
  128 KB) are priced in Standard, though Standard bills their real size; the classes' higher
  request prices are not counted; the Standard rate is the average over tiers, never below
  the marginal tier rate.
- Fails closed: no Standard storage in that account and Region (the move cannot be priced);
  class storage no longer billed in the last `STILL_BILLED_DAYS` days. Intelligent-Tiering is
  never read here: it already moves read objects back to Frequent Access with no retrieval
  fee (AWS already applies it).
- Confidence: from the days billed (high ≥ 28, medium ≥ 14). Note: copying the objects
  already there reads each one once (a one-off retrieval fee, not in the monthly figure).
- Partial month: a bucket billed on fewer days than the window is not scaled up; the saving
  is what those days cost (it under-states a month), at the lower confidence.
- Risk: the environment factor only (no data is lost; the class can be changed back).
- How to do it: save the lifecycle configuration, remove the transition to the class, change
  any upload that asks for the class, then copy the objects in place with
  `--storage-class STANDARD` (console: Management tab, Lifecycle rules; Objects, Actions,
  Edit storage class). Rollback: put the saved lifecycle configuration back.

### R14_s3_int_frequent: S3 Intelligent-Tiering with nothing to tier

- Detects: a bucket in S3 Intelligent-Tiering where no data left the Frequent Access tier in
  30 days, so the monitoring fee bought nothing.
- Reads: `TimedStorage-INT-FA-ByteHrs`, `TimedStorage-INT-{IA,AIA,AA,DAA}-ByteHrs`,
  `Monitoring-Automation-INT`.
- Formula: saving = the monitoring fee over the 30 days. Frequent Access storage and
  requests cost the same as S3 Standard in every Region (Price List, tested), so the fee is
  the whole difference.
- Conditions (fail closed): Frequent Access billed from the first day of the window to within
  `STILL_BILLED_DAYS` of its end, on ≥ 28 days (objects not accessed for 30 consecutive days
  move to Infrequent Access, so none moving means the data older than 30 days is read); no
  bytes in any lower tier; the newest day's data at most `INT_GROWTH_LIMIT` (2) times the
  first day's (new data may still cool).
- Confidence: medium (the access pattern may change). Notes: copying objects back is one COPY
  request per object, about two months of the fee.
- Risk: environment + `loses_automatic_tiering` (10).
- How to do it: as above, from Intelligent-Tiering to Standard.

### R3b_rds_piops_gp3: RDS io1/io2 storage whose IOPS gp3 includes

- Detects: an RDS DB instance on io1 or io2 whose provisioned IOPS fit inside what gp3
  includes at no charge.
- Reads (per DB ARN): `RDS:PIOPS`, `RDS:Multi-AZ-PIOPS`, `RDS:IO2-PIOPS`,
  `RDS:Multi-AZ-IO2-PIOPS` (IOPS-Mo) and `RDS:PIOPS-Storage`, `RDS:Multi-AZ-PIOPS-Storage`,
  `RDS:PIOPS-Storage-IO2`, `RDS:Multi-AZ-PIOPS-Storage-IO2` (GB-Mo). Not read: Multi-AZ DB
  clusters (`RDS:Multi-AZCluster-*`, or `:cluster:` in the ARN) and SQL Server mirroring
  (`RDS:Mirror-*`).
- Provisioned IOPS and GB per day = the day's IOPS-Mo or GB-Mo quantity × days in that month
  (the charges are prorated); the threshold uses the highest day of the window.
- gp3 includes 3,000 IOPS and 125 MiB/s at every size and engine; 12,000 IOPS and 500 MiB/s
  from 400 GiB (200 GiB for Oracle), not for SQL Server (RDS DB instance storage page). From
  the bill alone the engine is unknown, so the baseline is 3,000; with the scanned database
  (matched by ARN) the engine and size give the larger one.
- Formula: now = IOPS now × the DB's own IOPS rate + GB now × its own GB rate; after = GB now
  × its GB rate × (1 + `GP3_GB_MARGIN`). The Price List of 25 Dec 2026 (every Region, engine
  and deployment, recorded in `tests/fixtures/pricing/rules_4c_prices.json`) never prices gp3
  more than 2.34% above io1 or io2 per GB for the same engine and deployment (Oracle io2 in
  ap-northeast-2); the margin is 3%.
- Fails closed: highest IOPS above the baseline; IOPS no longer billed in the last 2 days.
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
  traffic); any bytes; deleted in the last 2 days. Gateway Load Balancer endpoints
  (`VpcEndpoint-GWLBE-*`) and resource endpoints are not read.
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
- Different usage types: the two S3 rules read disjoint usage types (tested); R15 reads only
  `VpcEndpoint-*` and R10 only `NatGateway-*` (tested on one bill).
- R8 (Savings Plan): S3 storage, RDS storage and VPC endpoints are not Savings Plan eligible,
  so R8's netting of R4 to R7 needs nothing new.
- Credits, refunds and discounts: not usage (ChargeCategory Credit or Adjustment), never in
  `cost_resource_daily`; a saving is the usage cost before them (tested with Credit, Refund,
  EdpDiscount and BundledDiscount lines on the same resources).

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
  AmazonS3 (CloudWatch Logs and EFS also bill `TimedStorage-ByteHrs`).
- The PRD's "8 to 10" is not reached: after the split with the moves, four rules have a
  saving the bill alone supports. This is a founder decision (below).
- No migration, no new table.

## Founder decisions

1. Accept four rules for 4c-1 (partial), or ask for the "check with moves" ones too.
2. Lambda idle provisioned concurrency: as a rule (bill-only, overlapping M21 and needing R8
   netting) or only as M21.
3. RDS Multi-AZ on non-production databases: as a rule, or only through the moves.

## Sources

All read 25 Dec 2026.

- Understanding your AWS billing and usage reports for Amazon S3 (usage-type table):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/aws-usage-report-understand.html
- Understanding and managing Amazon S3 storage classes (minimum durations, 128 KB minimum,
  retrieval fees, Intelligent-Tiering has no retrieval fee):
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/storage-class-intro.html
- How S3 Intelligent-Tiering works (30 and 90 days without access; objects under 128 KB not
  monitored): https://docs.aws.amazon.com/AmazonS3/latest/userguide/intelligent-tiering-overview.html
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
  Region: AmazonS3 version 20261214230727 (published 2026-12-14T23:07:27Z), AmazonRDS version
  20261218175724 (2026-12-18T17:57:24Z), AmazonVPC us-east-1 version 20261214171413
  (2026-12-14T17:14:13Z).
