"""Guard: every SavingsPlanNegation line the fixture writes has the shape AWS documents.

AWS pages, read 26 Dec 2026 (the first three again on 30 Dec 2026, unchanged):

- Understanding Savings Plans (CUR guide), https://docs.aws.amazon.com/cur/latest/userguide/cur-sp.html:
  "SavingsPlanNegation line items offset the unblended cost of SavingsPlanCoveredUsage, and
  grouped at the hourly level by SavingsPlanARN, Operation, Usage Type, and Availability Zone.
  Therefore, one SavingsPlanNegation line item might correspond to multiple
  SavingsPlanCoveredUsage line items." Its example: covered UsageAmount 1 and 0.5, UnblendedCost
  0.0052 and 0.0026; the negation UsageAmount -1.5, UnblendedCost -0.0078, the same
  SavingsPlanARN, UsageType, ProductCode and hour, SavingsPlanRate and SavingsPlanEffectiveCost
  blank, LineItemDescription "SavingsPlanNegation used by AccountId : 5555555555555 and
  UsageSku : K7ERD2Q28HHU97DT". The page's examples "include only a few key AWS CUR columns";
  ResourceId is not among them, so the example says nothing either way about it.
- CUR 2.0 line item columns, https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-line-item.html:
  "SavingsPlanNegation - Any offset cost through your Savings Plan benefit that's associated
  with the corresponding Savings Plan covered usage item"; "The UnblendedCost is the
  UnblendedRate multiplied by the UsageAmount."
- Savings Plans details, https://docs.aws.amazon.com/cur/latest/userguide/savingsplans-columns.html:
  SavingsPlanEffectiveCost and SavingsPlanRate, "Line items applicable:
  SavingsPlanCoveredUsage" (not the negation).
- CUR 2.0 pricing columns, https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2-pricing.html:
  says nothing about negation lines.

So, per negation line (``DOCUMENTED``; the rest is the fixture's own choice, pinned here so a
change to it is made on purpose):

==========================================  =================================  ===============
column                                      on the negation line               source
==========================================  =================================  ===============
line_item_usage_amount                      -(sum of its covered lines' usage)  cur-sp example
line_item_unblended_cost                    -(sum of their unblended cost)      cur-sp example
line_item_resource_id                       "" (none)                           cur-sp grouping
savings_plan_savings_plan_a_r_n             the covered lines' ARN              cur-sp example
savings_plan_savings_plan_effective_cost    blank (0 in the fixture)            cur-sp, SP details
line_item_unblended_rate                    the covered rate: rate x usage      dictionary
                                            = cost
pricing_public_on_demand_cost               0                                   not documented
line_item_blended_cost, _net_unblended      = unblended cost                    not documented
resource_tags                               the covered lines' tags when they   not documented
                                            all share them, else none
                                            (``negation_tags="none"``: none)
==========================================  =================================  ===============

The blank resource ID follows from the documented grouping, not from the example: a line
grouped by ARN, operation, usage type and Availability Zone, which "might correspond to
multiple" covered lines, belongs to no one resource (a third-party issue report, Red Hat
COST-5098, read only as a search snippet, says the same of real bills). The fixture is daily,
so its groups are per day; the
example's description names one account and one usage SKU, so groups are per usage account
and SKU (product code and Region) too.
"""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from decimal import Decimal
from typing import Any

import pyarrow as pa
import pytest

from cur_fixture import BillingPeriod, Resource, generate

SEPT = BillingPeriod(2026, 9)
NOV = BillingPeriod(2026, 11)
SP_ARN = "arn:aws:savingsplans::111111111111:savingsplan/0f0e0d0c-demo-compute-sp"

#: AWS's grouping (cur-sp.html) plus the account and SKU its example's description names.
GROUP = (
    "identity_time_interval",
    "savings_plan_savings_plan_a_r_n",
    "line_item_operation",
    "line_item_usage_type",
    "line_item_availability_zone",
    "line_item_usage_account_id",
    "line_item_product_code",
    "product_region_code",
)


def _web(i: int, **changes: Any) -> Resource:
    r = Resource(
        f"web-{i}",
        ("444455556666", "shared"),
        "us-east-1",
        "us-east-1a",
        "AmazonEC2",
        "USE1-BoxUsage:t3.medium",
        "RunInstances",
        f"i-0negation00000000{i}",
        "Hrs",
        0.0416,
        24,
        {"app": "web"},
        "t3.medium",
        sp_covered=True,
    )
    return dataclasses.replace(r, **changes)


def _lambda(i: int, gb_seconds: float) -> Resource:
    return Resource(
        f"fn-{i}",
        ("444455556666", "shared"),
        "eu-west-2",
        "",
        "AWSLambda",
        "EUW2-Lambda-GB-Second",
        "Invoke",
        f"arn:aws:lambda:eu-west-2:444455556666:function:fn{i}",
        "Lambda-GB-Second",
        0.0000166667,
        gb_seconds,
        sp_covered=True,
    )


#: Each bill as (period, generate's other arguments); ``_bill`` adds the negation tags shape.
BILLS: dict[str, tuple[BillingPeriod, dict[str, Any]]] = {
    "default": (SEPT, {}),
    "default, split": (SEPT, {"split": True}),
    "default, February": (BillingPeriod(2026, 2), {}),
    # One group, two covered instances (as the guide's 1 + 0.5 hours): one negation a day.
    "two instances, one group": (
        NOV,
        {"resources": [_web(1), _web(2, daily_amount=12, jitter=0.5)]},
    ),
    # The same group with different tags: still one negation, and it carries no tags.
    "two instances, two tag sets": (
        NOV,
        {"resources": [_web(1), _web(2, tags={"app": "api"})]},
    ),
    # Each instance differs from web-1 in exactly one grouping key (Availability Zone, usage
    # type, operation, usage account), so each is a group of its own: a grouping that drops any
    # one of those keys merges two of them, and the one-negation-per-group check fails.
    "one key apart": (
        NOV,
        {
            "resources": [
                _web(1),
                _web(2, az="us-east-1b"),
                _web(3, usage_type="USE1-BoxUsage:t3.large"),
                _web(4, operation="RunInstances:0002"),
                _web(5, account=("777788889999", "other")),
            ]
        },
    ),
    "two functions, no Availability Zone": (
        NOV,
        {"resources": [_lambda(1, 24_000.0), _lambda(2, 1_000.0)]},
    ),
}
#: Whether a negation line carries its covered lines' tags is not documented (see the table),
#: so the fixture writes both: ``shared`` (the default) and ``none``.
SHAPES = ("shared", "none")


def _bill(name: str, negation_tags: str = "shared") -> pa.Table:
    period, kwargs = BILLS[name]
    return generate(period, negation_tags=negation_tags, **kwargs).table


def _d(value: float) -> Decimal:
    return Decimal(str(value))


def _key(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row[c] for c in GROUP)


def _lines(table: pa.Table) -> tuple[dict[Any, list[dict[str, Any]]], list[dict[str, Any]]]:
    covered: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    negations: list[dict[str, Any]] = []
    for row in table.to_pylist():
        if row["line_item_line_item_type"] == "SavingsPlanCoveredUsage":
            covered[_key(row)].append(row)
        elif row["line_item_line_item_type"] == "SavingsPlanNegation":
            negations.append(row)
    return covered, negations


@pytest.mark.parametrize("negation_tags", SHAPES)
@pytest.mark.parametrize("name", sorted(BILLS))
def test_negation_lines_have_the_documented_shape(name: str, negation_tags: str) -> None:
    covered, negations = _lines(_bill(name, negation_tags))
    assert negations, "the bill has Savings Plan covered usage, so it has negations"
    # "You'll see a corresponding SavingsPlanNegation for each SavingsPlanCoveredUsage line
    # item", grouped: exactly one negation per group, and none without covered usage.
    by_group: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for n in negations:
        by_group[_key(n)].append(n)
    assert sorted(by_group, key=repr) == sorted(covered, key=repr)
    assert all(len(ns) == 1 for ns in by_group.values())

    for key, [n] in by_group.items():
        group = covered[key]
        usage = sum((_d(c["line_item_usage_amount"]) for c in group), Decimal(0))
        cost = sum((_d(c["line_item_unblended_cost"]) for c in group), Decimal(0))
        # cur-sp example: UsageAmount 1 + 0.5 covered, -1.5 on the negation.
        assert n["line_item_usage_amount"] < 0, key
        assert _d(n["line_item_usage_amount"]) == -usage, key
        # cur-sp example: UnblendedCost 0.0052 + 0.0026 covered, -0.0078 on the negation.
        assert n["line_item_unblended_cost"] < 0, key
        assert _d(n["line_item_unblended_cost"]) == -cost, key
        # Grouped by ARN, operation, usage type and AZ: no one resource's line.
        assert n["line_item_resource_id"] == "", key
        assert n["savings_plan_savings_plan_a_r_n"] == SP_ARN, key
        # SavingsPlanEffectiveCost applies to SavingsPlanCoveredUsage only; blank here.
        assert n["savings_plan_savings_plan_effective_cost"] in (None, 0.0), key
        # Dictionary: UnblendedCost = UnblendedRate x UsageAmount (to the fixture's 6 places).
        rate = Decimal(n["line_item_unblended_rate"])
        assert abs(rate * _d(n["line_item_usage_amount"]) - -cost) <= Decimal("1e-6") * len(
            group
        ), key
        assert {c["line_item_unblended_rate"] for c in group} == {n["line_item_unblended_rate"]}
        assert n["line_item_line_item_description"].startswith(
            f"SavingsPlanNegation used by AccountId : {n['line_item_usage_account_id']} and "
            "UsageSku : "
        ), key
        # Not documented, the fixture's choice: no list cost of its own; blended and net
        # costs are the unblended cost (the fixture bills no discount).
        assert n["pricing_public_on_demand_cost"] == 0.0, key
        assert n["line_item_blended_cost"] == n["line_item_unblended_cost"], key
        assert n["line_item_net_unblended_cost"] == n["line_item_unblended_cost"], key
        # Not documented either way: ``shared`` keeps the group's tags when every covered line
        # has the same; ``none`` (what third-party reports describe) is an empty map.
        tag_sets = {tuple(c["resource_tags"]) for c in group}
        if negation_tags == "shared":
            assert tuple(n["resource_tags"]) == (tag_sets.pop() if len(tag_sets) == 1 else ()), key
        else:
            assert n["resource_tags"] == [], key
        for column in ("line_item_usage_start_date", "line_item_usage_end_date", "pricing_unit"):
            assert {c[column] for c in group} == {n[column]}, (key, column)


def test_negations_net_covered_usage_and_cost_to_zero() -> None:
    """Summed over the bill, covered usage plus its negations is zero hours and zero billed
    cost: a reader that sums ``line_item_usage_amount`` as usage sees no covered hours (on AWS's
    bill as here), and one that adds them twice is caught."""
    table = generate(SEPT).table
    covered, negations = _lines(table)
    rows = [r for group in covered.values() for r in group] + negations
    assert sum((_d(r["line_item_usage_amount"]) for r in rows), Decimal(0)) == 0
    assert sum((_d(r["line_item_unblended_cost"]) for r in rows), Decimal(0)) == 0
    assert len(negations) == SEPT.days  # one covered instance, one negation a day


@pytest.mark.parametrize("name", sorted(BILLS))
def test_untagged_negations_change_only_the_negation_lines_tags(name: str) -> None:
    """``negation_tags="none"`` writes the same bill with every SavingsPlanNegation line's
    ``resource_tags`` an empty map: no row added, dropped or moved, no other column changed,
    and the covered lines keep their tags. The default is ``shared``, unchanged (the API
    digests ``MAIN_DIGEST`` and ``BEFORE_DIGEST`` hash it)."""
    period, kwargs = BILLS[name]
    default = generate(period, **kwargs).table
    shared = _bill(name, "shared")
    none = _bill(name, "none")
    assert default.equals(shared)
    assert none.schema == shared.schema
    assert none.num_rows == shared.num_rows
    for column in shared.schema.names:
        if column != "resource_tags":
            assert none[column].equals(shared[column]), column
    kinds = shared["line_item_line_item_type"].to_pylist()
    for kind, before, after in zip(
        kinds,
        shared["resource_tags"].to_pylist(),
        none["resource_tags"].to_pylist(),
        strict=True,
    ):
        assert after == ([] if kind == "SavingsPlanNegation" else before), kind


def test_untagged_negations_move_tags_on_a_bill_whose_group_shares_them() -> None:
    """On the default bill every negation's group shares one tag set, so the two shapes differ
    there: ``shared`` carries the covered instance's tags, ``none`` carries none."""
    tags = {
        "shared": _negation_tags(_bill("default", "shared")),
        "none": _negation_tags(_bill("default", "none")),
    }
    assert tags["shared"] == {(("user_app", "web"), ("user_env", "prod"))}
    assert tags["none"] == {()}


def _negation_tags(table: pa.Table) -> set[tuple[Any, ...]]:
    _, negations = _lines(table)
    return {tuple(n["resource_tags"]) for n in negations}


def test_an_unknown_negation_tags_shape_is_refused() -> None:
    with pytest.raises(ValueError, match="negation_tags"):
        generate(SEPT, negation_tags="kept")  # type: ignore[arg-type]
