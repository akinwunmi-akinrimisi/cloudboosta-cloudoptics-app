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

`price_list_eu_west_2_compute.json` and `price_list_eu_west_2_other.json` are **real** Price List
products for eu-west-2, copied verbatim (product, attributes, on-demand terms, SKU, prices,
`version` 20261210235912 / `publicationDate` 2026-12-10T23:59:12Z) from the public bulk files,
fetched 22 Dec 2026, into the `GetProducts` document shape above:

- https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSLambda/current/eu-west-2/index.json
- https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonECS/current/eu-west-2/index.json
- the same path for AWSELB, AmazonVPC, AmazonDynamoDB, AmazonS3 and AmazonEC2

Only rows with `regionCode` eu-west-2 are kept (what `GetProducts` returns with the `regionCode`
filter). Each file keeps the decoy rows that a loose filter would also catch: Arm and Windows
Fargate, Outposts and trust-store load balancers, DynamoDB Standard-IA, S3 annotation requests,
Multi-AZ gp3 and regional NAT gateways. `tests/test_catalogue_price_list.py` checks that every
cost term names exactly one SKU among them.

`lambda_duration_tiered.json` carries the real us-east-1 Arm duration attributes (group
`AWS-Lambda-Duration-ARM`, usage type `Lambda-GB-Second-ARM`, no `cpuArchitecture`); its SKU,
tier bounds and prices are still made up.
