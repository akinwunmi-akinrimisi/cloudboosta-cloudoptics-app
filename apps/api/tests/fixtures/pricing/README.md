# Price List fixtures

Each file is a JSON array of Price List product documents. The tests turn each document into
the string form `GetProducts` returns in `PriceList` ("The list of products that match your
filters. The list contains both the product metadata and the price information.", Array of
strings, `FormatVersion` `aws_v1`), and botocore's `Stubber` validates the response against the
`pricing` service model (botocore 1.45.3).

Shape: `product` (`productFamily`, `attributes`, `sku`), `serviceCode`, `terms.OnDemand.<sku>.<offerTermCode>`
(`effectiveDate`, `priceDimensions.<rateCode>` with `unit`, `beginRange`, `endRange`,
`pricePerUnit.USD`), `version`, `publicationDate`.

Sources (read 20 Dec 2026):
- https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html
- https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html

`data_transfer_free_tier.json` has a free first tier (`pricePerUnit.USD` "0.0000000000" from
`beginRange` 0) followed by paid tiers: the shape that must never be priced at zero (review #168
I1).

In the `FAKESKU*` files, values are made up (round prices). They are not AWS prices. No
fixture price ever enters code.

## Real rows (review of 22 Dec 2026)

`price_list_eu_west_2_compute.json` and `price_list_eu_west_2_other.json` (eu-west-2) and
`price_list_elb_us_east_1_eu_west_1.json` (us-east-1 and eu-west-1) are **real** Price List
products, copied verbatim (product, attributes, on-demand terms, SKU, prices, `version`,
`publicationDate`) from the public bulk files, fetched 22 Dec 2026, into the `GetProducts`
document shape above. Each service's file has its own version:

| File | Service | Version | Publication date |
|---|---|---|---|
| `price_list_eu_west_2_compute.json` | AWSLambda | 20261210235912 | 2026-12-10T23:59:12Z |
| `price_list_eu_west_2_compute.json` | AmazonECS | 20261210175500 | 2026-12-10T17:55:00Z |
| `price_list_eu_west_2_other.json` | AWSELB | 20261210175411 | 2026-12-10T17:54:11Z |
| `price_list_eu_west_2_other.json` | AmazonDynamoDB | 20261210175451 | 2026-12-10T17:54:51Z |
| `price_list_eu_west_2_other.json` | AmazonEC2 | 20261222000154 | 2026-12-22T00:01:54Z |
| `price_list_eu_west_2_other.json` | AmazonS3 | 20261214230727 | 2026-12-14T23:07:27Z |
| `price_list_eu_west_2_other.json` | AmazonVPC | 20261214171413 | 2026-12-14T17:14:13Z |
| `price_list_elb_us_east_1_eu_west_1.json` | AWSELB | 20261210175411 | 2026-12-10T17:54:11Z |

The bulk files are
`https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/<service>/current/<region>/index.json`
(for example
https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSLambda/current/eu-west-2/index.json).

Only rows with the file's `regionCode` are kept (what `GetProducts` returns with the
`regionCode` filter). Each file keeps the decoy rows that a loose filter would also catch: Arm
and Windows Fargate, Outposts, trust-store and reserved-LCU load balancers, DynamoDB
Standard-IA, S3 annotation requests, Multi-AZ gp3 and regional NAT gateways.
`tests/test_catalogue_price_list.py` checks that every cost term names exactly one SKU among
them.

`lambda_duration_tiered.json` carries the real us-east-1 Arm duration attributes (group
`AWS-Lambda-Duration-ARM`, usage type `Lambda-GB-Second-ARM`, no `cpuArchitecture`); its SKU,
tier bounds and prices are still made up.

## Region planner rows (6a-LOC, read 25 Dec 2026)

`price_list_location_6a.json` holds **real** Price List products for the region planner tests
(`tests/test_location.py`), copied verbatim into the `GetProducts` document shape from the
public bulk files fetched 25 Dec 2026: every on-demand EC2 product of the usage types
`LOS1-BoxUsage:t3.medium` and `LOS1-EBS:VolumeUsage.gp2` (Lagos Local Zone,
`af-south-1-los-1`), `AFS1-BoxUsage:t3.medium` and `AFS1-EBS:VolumeUsage.gp2` (Africa (Cape
Town), `af-south-1`), and the S3 products `AFS1-TimedStorage-ByteHrs`, `AFS1-Requests-Tier1`,
`EU-TimedStorage-ByteHrs` and `EU-Requests-Tier1` (`af-south-1`, `eu-west-1`).

| Service | Region | Version | Publication date |
|---|---|---|---|
| AmazonEC2 | af-south-1-los-1 | 20261224172308 | 2026-12-24T17:23:08Z |
| AmazonEC2 | af-south-1 | 20261224172308 | 2026-12-24T17:23:08Z |
| AmazonS3 | af-south-1, eu-west-1 | 20261214230727 | 2026-12-14T23:07:27Z |

The EC2 rows keep every product of each usage type: Linux, Windows (licence included, its
infrastructure-only `:box` product and, in Lagos, bring your own licence), RHEL, SUSE, Ubuntu Pro
and SQL Web. In both places Linux and the Windows `:box` products list one rate (Lagos 0.0624,
Cape Town 0.0542 USD an hour): the shape the planner must price as one product.

## Architecture moves (review of 25 Dec 2026)

`price_list_eu_west_2_arch.json` holds the rows the architecture moves M4 and M12 price (RDS
and ElastiCache instances, RDS storage) and the inter-AZ transfer M7 subtracts. Like the files
above it is copied verbatim from the public bulk files, fetched 25 Dec 2026, into the
`GetProducts` document shape:

| Service | Version | Publication date |
|---|---|---|
| AmazonRDS | 20261218175724 | 2026-12-18T17:57:24Z |
| AmazonElastiCache | 20261224221232 | 2026-12-24T22:12:32Z |
| AWSDataTransfer | 20261216201215 | 2026-12-16T20:12:15Z |

- **RDS.** MySQL and PostgreSQL `db.t3.micro`, `db.t4g.micro`, `db.m5.large`, `db.m6g.large`,
  `db.m7g.large`, `db.r5.large`, `db.r6g.large` and `db.r7g.large`, Single-AZ and Multi-AZ
  (`deploymentOption`), and gp2/gp3 storage in both. Decoys: the `UnusedBox:` rows (same
  instance type and engine, `InstanceUsage` is the one billed) and the `Any`-engine storage
  rows.
- **ElastiCache.** Redis and Valkey `cache.t3.micro`, `cache.t4g.micro`, `cache.r5.large`,
  `cache.r6g.large` and `cache.r7g.large`. Decoys: Outposts, Extended Support (years 1-2 and
  3) and SyncDurability node usage. In eu-west-2 Redis `cache.r7g.large` costs more than
  `cache.r5.large`, so M4 must skip a dearer twin.
- **Data transfer.** `DataTransfer-Regional-Bytes` (the inter-AZ charge, 0.01 per GB each way)
  and the `xAZ-In`/`xAZ-Out` rows, which AWS lists at 0.00 and the move must not pick.
  AWSDataTransfer rows carry `fromRegionCode`, not `regionCode`, so `price_source.api_filters`
  filters this service by `fromRegionCode` (`test_price_source.py`).

`tests/test_arch_moves.py::test_each_ref_names_one_real_sku` checks that every reference the
moves use names exactly one SKU here.

## Rules from the bill (ADR-031, read 25 Dec 2026)

`rules_4c_prices.json` is not in the `GetProducts` shape: it is a summary taken from the public
bulk files (`offers/v1.0/aws/AmazonS3` and `AmazonRDS`, `current/<region>/index.csv`) of all
37 Regions, fetched 25 Dec 2026: OnDemand terms, first price tier. `s3` has one price per usage
type (Region code removed), including the S3 Batch Operations prices (`BatchOperations-Jobs` per
job, `-Objects` per object, `-Manifest` per object listed) that price the one-off copy;
`rds_storage_gb_month` has the GB-month prices of gp3, io1 and io2
per Database Engine and deployment (Single-AZ, Multi-AZ, Mirror), editions merged, Multi-AZ DB
cluster rows left out. Every Region had the same versions: AmazonS3 20261214230727
(2026-12-14T23:07:27Z) and AmazonRDS 20261218175724 (2026-12-18T17:57:24Z).
`test_bill_rules_4c.py::test_the_price_list_backs_each_formula` checks the rules' price
assumptions against it. No price from it enters code.

## Data transfer between Availability Zones (T17, read 26 Dec 2026)

`price_list_data_transfer_intra_region.json` holds **real** AWSDataTransfer products for the
cross-AZ component (`costmap/options/components.yaml` `cross_az_transfer`), copied verbatim
(product, attributes, on-demand terms, SKU, prices, `version`, `publicationDate`) into the
`GetProducts` document shape from the public bulk files fetched 26 Dec 2026 (05:21-05:35 UTC):
https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSDataTransfer/current/eu-west-2/index.json
and the same path for `eu-west-1`, `us-east-1` and `af-south-1`.

| File | Service | Version | Publication date |
|---|---|---|---|
| `price_list_data_transfer_intra_region.json` | AWSDataTransfer | 20261216201215 | 2026-12-16T20:12:15Z |

Kept: every product whose `fromRegionCode` and `toRegionCode` are the Region and whose
`transferType` starts with `IntraRegion`, in all four Regions: the charged `IntraRegion` product
(`<prefix>-DataTransfer-Regional-Bytes`, 0.01 USD per GB; us-east-1's usage type has no prefix)
and the `IntraRegion-xAZ-In` / `IntraRegion-xAZ-Out` products listed at 0.00. Decoys from
eu-west-2 that a loose filter would also catch: internet outbound (`AWS Outbound`,
`EUW2-DataTransfer-Out-Bytes`, tiered) and London to Ireland (`InterRegion Outbound`
`EUW2-EU-AWS-Out-Bytes`, `InterRegion Inbound` `EUW2-EU-AWS-In-Bytes`). Rows carry
`fromRegionCode`, not `regionCode`. `tests/test_catalogue_price_list.py` checks that both cross-AZ
terms name exactly the charged product in each Region, through the documented `GetProducts`
filters and through the rate card's own match.

## One SKU per variant (PRICES-2, read 31 Dec 2026)

`price_list_rds_four_regions.json`, `price_list_apigw_four_regions.json` and
`price_list_cloudfront_edge.json` hold **real** Price List products, copied verbatim into the
`GetProducts` document shape from the public bulk files fetched 31 Dec 2026 with no AWS
credentials (the files `apps/api/scripts/price_ref_inventory.py --download` reads), for
eu-west-2, eu-west-1, us-east-1 and af-south-1. `tests/test_catalogue_price_refs.py` checks that each ref names
exactly one SKU per variant among them, decoys included.

| File | Service | Version | Publication date |
|---|---|---|---|
| `price_list_rds_four_regions.json` | AmazonRDS | 20261218175724 | 2026-12-18T17:57:24Z |
| `price_list_apigw_four_regions.json` | AmazonApiGateway | 20261210175445 | 2026-12-10T17:54:45Z |
| `price_list_cloudfront_edge.json` | AmazonCloudFront | 20261218175304 | 2026-12-18T17:53:04Z |

What was kept, per file:

- **AmazonRDS** (291 products): every Aurora `db.r6g.large` and `db.r6g.4xlarge` product (both
  engines, Standard and I/O-Optimized, and the capacity-reservation `UnusedBox` decoys; the
  second class is M23's two-class cluster, review #262 B1); every Aurora product
  whose usage type names Serverless or ACU (Serverless v2, and the Serverless v1 and Limitless
  decoys); every Aurora storage and I/O product (`Any` and engine rows, and the Limitless
  preview I/O row listed at 0.00); every `RDSProxy` product; every `db.m5.large` instance of the
  MySQL, PostgreSQL and MariaDB engines (Single-AZ, Multi-AZ, `UnusedBox`, the Outposts
  engines); and the General Purpose-GP3 storage and IOPS of the `Any`, MySQL, PostgreSQL and
  MariaDB engines (with the Multi-AZ DB cluster "readable standbys" and mirror decoys).
- **AmazonApiGateway** (36 products): the cache products of every size and the REST request
  products.
- **AmazonCloudFront** (32 products): the global file
  (https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudFront/current/index.json;
  CloudFront has no file per Region), every `CloudFront Outbound` transfer product and every
  `-Requests-Tier1` and `-Requests-Tier2-HTTPS` product. They carry no Region (`regionCode` and
  `fromRegionCode` are empty): they are priced by edge area (`fromLocation`, `location`).
