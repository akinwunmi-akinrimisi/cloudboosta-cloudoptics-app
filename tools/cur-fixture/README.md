# cur-fixture

Synthetic AWS CUR 2.0 (BCM Data Exports) tables for ingestion and engine tests.
`generate(BillingPeriod(2026, 9))` builds one period for a small scale-up; prices are
illustrative, so tests assert on relationships, not on AWS list prices.

## Split cost allocation rows (`generate(..., split=True)`)

Added for cost map stage 3. They follow these AWS pages, read 16 Dec 2026:

- CUR 2.0 split line item columns (`split_line_item_parent_resource_id`, `_split_cost`,
  `_unused_cost`, `_split_usage`):
  https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-split-line-item.html
- Split rows are extra rows; the shared resource's own row keeps its cost:
  https://docs.aws.amazon.com/cur/latest/userguide/split-cost-allocation-data.html
- ECS/EKS example (CPU:memory weighted 9:1; unused cost spread over the tasks):
  https://docs.aws.amazon.com/cur/latest/userguide/example-split-cost-allocation-data.html
- Networking example (allocated rows with `UnblendedCost` 0 and `SplitCost` set; the
  "(unattributed)" row on the NAT gateway ARN):
  https://docs.aws.amazon.com/cur/latest/userguide/example-split-cost-allocation-data-networking.html

What the fixture does:

- With `split=True` every row gets the four split columns (empty on ordinary rows) and the
  ordinary rows are exactly those of `split=False`.
- ECS: two rows per task per day (vCPU and memory; the real export is hourly) with
  `line_item_resource_id` = `arn:aws:ecs:<region>:<account>:task/<cluster>/<id>` (the form is
  unconfirmed until owner test T12), parent = the instance id, unblended cost 0, and the
  ECS-managed tags as CUR 2.0 `resource_tags` keys (`aws_ecs_cluster_name`,
  `aws_ecs_service_name`; the cost join accepts the colon form too).
- NAT gateway: allocated rows with `line_item_resource_id` = an instance or ENI id, parent =
  the NAT gateway ARN, and one unattributed row on the NAT ARN with
  `aws_networking_fca_allocated_account = (unattributed)`.
- `split_from_day`: AWS prepares split data from the opt-in onward and never backfills.
- `resources=`: bill a given list of resources instead of the default ones (the cost map tests
  bill the map's fixture accounts this way).
