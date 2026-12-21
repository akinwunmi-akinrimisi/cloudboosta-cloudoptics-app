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

Values are made up (`FAKESKU*`, round prices). They are not AWS prices and never enter code.
