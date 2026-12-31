# cur-fixture

Synthetic AWS CUR 2.0 (BCM Data Exports) tables for ingestion and engine tests.
`generate(BillingPeriod(2026, 9))` builds one period for a small scale-up; prices are
illustrative, so tests assert on relationships, not on AWS list prices.

## Savings Plan negation lines

A resource with `sp_covered=True` is billed as `SavingsPlanCoveredUsage` (on-demand cost, with
the Savings Plan ARN and its effective cost) and offset by `SavingsPlanNegation` lines in the
shape AWS documents. Pages read 30 Dec 2026 (first read 26 Dec 2026):

- Understanding Savings Plans: negations are "grouped at the hourly level by SavingsPlanARN,
  Operation, Usage Type, and Availability Zone. Therefore, one SavingsPlanNegation line item
  might correspond to multiple SavingsPlanCoveredUsage line items"; the example negates the
  covered usage (1 + 0.5 hours, -1.5) and cost (0.0052 + 0.0026, -0.0078), keeps the ARN and
  usage type, and leaves SavingsPlanRate and SavingsPlanEffectiveCost blank. Its examples
  "include only a few key AWS CUR columns", and the resource ID is not one of them:
  https://docs.aws.amazon.com/cur/latest/userguide/cur-sp.html
- CUR 2.0 line item columns ("UnblendedCost is the UnblendedRate multiplied by the
  UsageAmount"): https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html
- Savings Plans details (SavingsPlanEffectiveCost and SavingsPlanRate apply to
  SavingsPlanCoveredUsage only):
  https://docs.aws.amazon.com/cur/latest/userguide/savingsplans-columns.html

What the fixture does: one negation a day per group (Savings Plan ARN, operation, usage type,
Availability Zone, and the usage account, product and Region the example's description names),
right after the group's first covered line, with:

| Column | On the negation line | Source |
| --- | --- | --- |
| `line_item_usage_amount` | minus the group's covered usage | cur-sp example |
| `line_item_unblended_cost` | minus the group's covered unblended cost | cur-sp example |
| `line_item_resource_id` | `""` (none) | the documented grouping: a line that may cover several covered lines belongs to no one resource (the example's table leaves the column out; a third-party report, Red Hat COST-5098, says real negation lines have none) |
| `savings_plan_savings_plan_a_r_n` | the covered lines' ARN | cur-sp example |
| `savings_plan_savings_plan_effective_cost` | blank (0, as on the fixture's other lines) | cur-sp example, Savings Plans details |
| `line_item_unblended_rate` | the covered rate, so rate × usage = cost | line item columns |
| `line_item_line_item_description` | `SavingsPlanNegation used by AccountId : … and UsageSku : …` (an illustrative SKU) | cur-sp example |
| `pricing_public_on_demand_cost` | 0 | not documented |
| `line_item_blended_cost`, `line_item_net_unblended_cost` | the unblended cost | not documented |
| `resource_tags` | the covered lines' tags when they all share them, else none; with `negation_tags="none"`, none | not documented |

`tests/test_negation_shape.py` asserts this table on every negation line. Tags are an open
question: AWS does not say whether a real negation line carries the covered resource's tags
(Understanding Savings Plans, the CUR 2.0 line item columns and the CUR 2.0 resource tags
column, read 30 and 31 Dec 2026, are silent; a third-party report, Red Hat COST-5098, says real
negation lines have no tags, and COST-5148 that they have no resource IDs). So the generator
writes both:

- `generate(..., negation_tags="shared")`, the default: as in the table above.
- `generate(..., negation_tags="none")`: every negation line's `resource_tags` is an empty map.
  Nothing else changes: the same rows in the same order, the same costs, and the covered lines
  keep their tags (the guard checks this on every bill).

The difference shows only where billed (unblended) and net cost are grouped by tag. AWS bills
covered usage at its on-demand price and offsets it with negation lines for the same amount; the
Savings Plan's own fee is billed on separate lines. With `shared`, the covered usage nets to zero
under its tag. With `none`, the tag shows its full on-demand cost and the untagged row carries
the negation (the same amount, negative); grouped by service as well, that is the untagged
`AmazonEC2` row, while the fee stays on its own `ComputeSavingsPlans` row. Amortised cost by
tag and every total are the same (`apps/api/tests/test_exports.py` and
`test_ingestion_pipeline.py` pin both shapes). The default stays `shared` until a real export
settles it, because the API's bill digests (`MAIN_DIGEST`, `BEFORE_DIGEST`) hash its tag rows.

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
