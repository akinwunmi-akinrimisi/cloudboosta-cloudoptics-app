"""The cost map in its reader's currency (``costmap.local``; PRD v2 CUR AC7, review B1 and B2).

Pure checks of the share-out (S35, the #149 rule, moved from the web to the server) and of
which days' rates a ``map_cost`` row takes. The routes are checked end to end in
``test_cur_money`` (the reviewer's case) and ``test_costmap_cost_routes``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal

import pytest

from cloudoptics.costmap import local
from cloudoptics.fx import shown

D = Decimal


@dataclass
class Row:
    bucket: str
    cost_usd: Decimal
    account_id: str = "111122223333"
    resource_id: str | None = None
    usage_type_group: str = "compute"
    source: str = "bill"
    region: str | None = "us-east-1"
    detail: str | None = None
    node_id: str | None = None


def test_cur_ac7_share_out_adds_up_to_the_total_rounded_once() -> None:
    """Random rows (credits, sub-unit lines, three-way splits): when the rows are within one
    minor unit each of the total, the rows shown add up to the total shown, each within one
    minor unit of its exact value; otherwise each is rounded alone (the gap stays visible)."""
    rand = random.Random(20261224)  # noqa: S311 - test cases, not secrets
    for currency in ("NGN", "USD", "UGX", "KWD"):
        unit = D(1).scaleb(-shown.minor_digits(currency))
        for _ in range(400):
            n = rand.randint(1, 12)
            rows = [
                D(rand.randint(-5_000_000, 200_000_000)) / D(10**6) * D("1612.37") for _ in range(n)
            ]
            drift = D(rand.randint(-n, n)) / D(10**7)
            total = sum(rows, D(0)) + drift
            parts, whole = local.share_out(rows, total, currency)
            assert whole == shown.round_money(total, currency)
            assert all(p == p.quantize(unit) for p in parts)
            assert all(abs(p - r) < unit for p, r in zip(parts, rows, strict=True))
            assert sum(parts, D(0)) == whole


def test_cur_ac7_share_out_of_a_nat_split_three_ways_in_naira() -> None:
    # 45.82 / 3 = 15.273333… per application at ₦1,612.37/$: ₦24,626.26 and a third each.
    rate = D("1612.37")
    rows = [D("15.273333") * rate] * 3 + [D(0), D("0.000001") * rate]
    parts, whole = local.share_out(rows, D("45.82") * rate, "NGN")
    assert whole == D("73878.79")
    assert parts == [D("24626.27"), D("24626.26"), D("24626.26"), D("0.00"), D("0.00")]


def test_cur_ac7_share_out_rounds_each_row_alone_when_far_from_the_total() -> None:
    parts, whole = local.share_out([D("10.005"), D("20.015")], D("100"), "USD")
    assert (parts, whole) == ([D("10.00"), D("20.02")], D("100.00"))  # half to even, alone


def ledger(currency: str = "NGN", missing: bool = False) -> local.Local:
    out = local.Local(currency, missing=missing)
    out.by_group = {("111122223333", "i-1", "compute"): D(1500)}
    out.by_resource = {("111122223333", "i-1"): D(1550), ("111122223333", "i-2"): D(1600)}
    out.transfer = {("111122223333", "us-east-1"): D(1520)}
    out.category = {("111122223333", "Credit"): D(1600)}
    out.whole = D(1533)
    return out


def test_cur_ac7_b2_each_row_takes_its_own_days_rates() -> None:
    """A row takes its resource's usage group, else its resource, else its kind of charge,
    else the whole bill (review B2): never the blended rate when its own days are known."""
    led = ledger()
    assert led.factor(Row("node", D(1), resource_id="i-1")) == 1500
    assert led.factor(Row("node", D(1), resource_id="i-1", usage_type_group="storage")) == 1550
    # A line from AWS split cost data has no usage group of its own in the bill: its resource.
    assert led.factor(Row("node", D(1), resource_id="i-1", source="aws_split")) == 1550
    assert led.factor(Row("costed_not_discovered", D(1), resource_id="i-2")) == 1600
    assert led.factor(Row("region_unattributed", D(1))) == 1520
    assert led.factor(Row("no_resource", D(1), detail="Credit")) == 1600
    assert led.factor(Row("no_resource", D(1), detail="Tax")) == 1533
    assert led.factor(Row("node", D(1), resource_id="i-9")) == 1533
    assert led.amount(Row("node", D(100), resource_id="i-1")) == D(150000)


@pytest.mark.parametrize(("currency", "missing"), [("USD", False), ("NGN", True)])
def test_cur_ac7_usd_reader_or_a_missing_rate_shows_usd(currency: str, missing: bool) -> None:
    led = ledger(currency, missing)
    assert led.factor(Row("node", D(1), resource_id="i-1")) == 1
    money = led.shown(D("2.675"))
    assert (money.amount, money.currency, money.no_rate) == ("2.68", "USD", missing)


def test_cur_ac7_shown_sum_is_rounded_once_half_even() -> None:
    led = ledger()
    led.estimated, led.basis = True, "official"
    money = led.shown(D("0.125") + D("0.0"))
    assert (money.amount, money.currency, money.estimated, money.kind) == (
        "0.12",
        "NGN",
        True,
        "days",
    )


def test_cur_ac7_group_totals_and_not_in_application() -> None:
    led = ledger()
    led.node = {"a": D(1000), "b": D(300), "c": D(50)}

    @dataclass
    class M:
        group_id: str
        node_id: str
        share: Decimal | None
        allocation_rule: str | None
        left_out: bool = False

    led.memberships = [
        M("g1", "a", D(1), "own:x"),
        M("g1", "b", D("0.5"), "even"),
        M("g2", "b", D("0.5"), "even"),
        M("g3", "b", None, None, left_out=True),
    ]
    totals = led.group_totals()
    assert totals["g1"] == (D(1150), D(150))  # type: ignore[index]
    assert totals["g2"] == (D(150), D(150))  # type: ignore[index]
    assert led.group_cost("g1") == D(1150)  # type: ignore[arg-type]
    # "c" is in no group; g3 is left out with no share (counts 0).
    assert led.not_in_application() == D(50)
