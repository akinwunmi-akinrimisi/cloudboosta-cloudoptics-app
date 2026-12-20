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

Values are made up (`FAKESKU*`, round prices). They are not AWS prices and never enter code.
