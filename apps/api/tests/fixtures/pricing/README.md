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
