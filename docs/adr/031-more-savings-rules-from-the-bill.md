# ADR-031: More savings rules from the bill (PRD v2 4c-RULES)

- Status: Draft, planning list (25 Dec 2026). Pushed early so the cost map moves work
  (branch `costmap-moves-m1-m12`) can check it for overlap.
- PRD: docs/15_prd_v2.md §4c "8 to 10 more savings rules (S3, NAT and data transfer, Lambda,
  deeper RDS)". Exit gate: "New rules each tested against real or recorded bills".

## Split with the cost map moves

A move (ADR-023 §6 M1 to M12, ADR-024 §5 to §6 M13 to M36) never repeats an `analysis/` rule,
and a rule never repeats a move. Rules here are what the CUR 2.0 bill alone shows: line item
usage types, usage amounts and costs per resource. No map graph, no customer answers, no
CloudWatch metrics.

Not built as rules, because they are moves:

| Idea | Move | Why it is a move |
|---|---|---|
| S3/DynamoDB gateway endpoint instead of NAT | M1 | Needs route tables and endpoints from the map graph; the S3 share of NAT bytes is not on the bill |
| Graviton for RDS / ElastiCache | M4 | Needs a rebuild decision and answers |
| Lambda on arm64 | M5 | Needs a rebuild decision and answers |
| One NAT gateway instead of one per AZ / a NAT per AZ | M7, M11 | Needs the map graph and the down-time answer |
| Multi-AZ for a live production database | M12 | Needs the live and down-time answers |
| Aurora Standard ↔ I/O-Optimized | M23 (built) | Bill-based move already in `costmap/deploy/tune.py` |
| S3 internet egress → CloudFront | M32 (built) | Re-platform move already in `costmap/deploy/replatform.py` |

## Planned rules

Every rule reads `cost_resource_daily` (CUR 2.0 `line_item_usage_account_id`,
`product_region_code`, `line_item_product_code`, `line_item_usage_type`,
`line_item_resource_id`, `line_item_usage_amount`, and the effective cost the ingestion
derives from `line_item_unblended_cost` and the commitment columns). Usage types below drop
the Region prefix (`USE1-`, `EU-`, none in us-east-1), as the S3 usage-type table does.

| Rule id | Plain title | CUR usage types read | Why bill-only | Status |
|---|---|---|---|---|
| `R14_s3_ia_reads` | S3 data kept in an infrequent-access class but read so often that S3 Standard would cost less | `TimedStorage-SIA-ByteHrs`, `TimedStorage-SIA-SmObjects`, `Retrieval-SIA`; the same for `ZIA` and `GIR`; `TimedStorage-ByteHrs` for the account's own Standard rate | Storage, small-object and retrieval charges are per bucket on the bill | Build |
| `R14_s3_int_frequent` | S3 Intelligent-Tiering where nothing ever leaves the frequent tier, so the monitoring fee buys nothing | `TimedStorage-INT-FA-ByteHrs`, `TimedStorage-INT-IA-ByteHrs`, `TimedStorage-INT-AIA-ByteHrs`, `TimedStorage-INT-AA-ByteHrs`, `TimedStorage-INT-DAA-ByteHrs`, `Monitoring-Automation-INT` | Tier storage and the monitoring fee are per bucket on the bill | Build |
| `R3_rds_io1_gp3` | RDS Provisioned IOPS storage whose IOPS fit what gp3 includes for free | `RDS:PIOPS-Storage`, `RDS:PIOPS` (and the Multi-AZ variants); `RDS:GP3-Storage` / `RDS:GP2-Storage` for the account's own gp3 rate | Provisioned GB and IOPS are per database on the bill (PRD FR-ANA-03 already names RDS storage) | Build after the Price List check of usage-type names and prices |
| `R3_rds_gp2_gp3` | RDS gp2 storage to gp3 | `RDS:GP2-Storage`, `RDS:GP3-Storage` | Per database on the bill | Price check first: if RDS gp3 costs the same per GB as gp2 (as AWS lists it in us-east-1), there is no saving and it is left out |
| `R15_s3_acceleration` | S3 Transfer Acceleration charges on a bucket | `*-AWS-In-ABytes*`, `*-AWS-Out-ABytes*` | Accelerated bytes and their charge are per bucket on the bill | Investigating (usage-type shape for internet uploads) |
| `R19_rds_backup_storage` | RDS backup storage beyond the free allowance | `RDS:ChargedBackupUsage` | On the bill | Investigating (resource id shape; whether any saving can be bounded) |
| `R16_lambda_provisioned_idle` | Lambda provisioned concurrency paid for but mostly unused | `Lambda-Provisioned-Concurrency[-ARM]`, `Lambda-Provisioned-GB-Second[-ARM]` | Allocated and used GB-seconds are per function on the bill | **Check with moves**: overlaps ADR-024 M21 (built), which uses metrics and answers |
| `R18_rds_multi_az_nonprod` | Multi-AZ on a database tagged non-production | `Multi-AZUsage:db.*`, `RDS:Multi-AZ-*-Storage`, `resource_tags` env tag | Usage types and the tag are on the bill | **Check with moves**: next to M12 (the opposite direction) and M8 |

## Left out, with the reason

- S3 Standard data that is never read, moved to Intelligent-Tiering or a colder class: the bill
  has the bytes and the GET count per bucket, but not the object count or object sizes. The
  monitoring fee, the 128 KB minimums and the per-object transition fee depend on them, so no
  positive saving can be bounded from the bill. Needs S3 Storage Lens or S3 Inventory.
- S3 incomplete multipart uploads and noncurrent versions: billed inside the class's
  `TimedStorage-*` usage types, not as their own line (S3 usage-type table), so the bill cannot
  show them.
- Inter-AZ, inter-Region and internet egress hotspots: the bill shows where the bytes are
  billed but no fix with a saving that can be bounded. They belong in the 4c "Network charges
  view", not in savings rules.
- Lambda memory right-sizing and request or duration anomalies: memory used is not on the bill;
  anomalies are covered by FR-ANA-08.

## Sources

To be completed with every page read, dated 25 Dec 2026, before the rules are merged.

- Understanding your AWS billing and usage reports for Amazon S3 (usage-type table), read
  25 Dec 2026: https://docs.aws.amazon.com/AmazonS3/latest/userguide/aws-usage-report-understand.html
