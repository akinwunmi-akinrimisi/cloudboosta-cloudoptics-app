"""#177 review fixes (22 Dec 2026): re-platform money, break-even, vetoes and front doors."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from deploy_helpers import TODAY
from test_deploy_replatform import by, ctx, run

from cloudoptics.costmap.deploy.commitments import Day
from cloudoptics.costmap.deploy.replatform import couldnt_check_text
from cloudoptics.costmap.deploy.types import Held

ENDS = datetime(2027, 12, 31, tzinfo=UTC)
SHARE = Decimal("0.7")


def _days(cid: str, freed: str, absorb: str) -> tuple[Day, ...]:
    return tuple(
        Day(Decimal(freed), Decimal(absorb), Decimal(0), cid, TODAY - timedelta(days=i))
        for i in range(1, 31)
    )


#: Carries over to Fargate (§4.6): a Compute Savings Plan.
CARRIED = Held("sp-c", "compute_sp", Decimal("1"), ENDS, None, None)
#: Never carries over to Fargate: an EC2 Instance Savings Plan.
NOT_CARRIED = Held("sp-e", "ec2_instance_sp", Decimal("1"), ENDS, "t3", "us-east-1")
#: The bill's present discount a month: effective 100 below list.
BILL = {"effective_cost_usd": Decimal("400"), "list_cost_usd": Decimal("500")}


def _m24(held: tuple[Held, ...], days: tuple[Day, ...], bill: dict[str, Decimal] | None):
    c = replace(ctx(bill=bill), held=held)
    return by(run(c, days=days, observed_share=SHARE), "M24", "ecs_fargate", "x86_64")[0]


# --- B1: the present's commitment discount (decided: fail closed) ------------------------------


def test_live_commitment_without_present_bill_is_couldnt_check() -> None:
    """A live held commitment, carried or not, with no bill figures for the present: the
    saving can't be fair to the present, so the option is couldn't-check with a fix."""
    for held, cid in ((CARRIED, "sp-c"), (NOT_CARRIED, "sp-e")):
        e = _m24((held,), _days(cid, "3", "3"), None)
        assert e.status == "couldnt_check", (cid, e.status, e.reason_key)
        assert e.reason_key == "couldnt_check:present_discount"
        assert e.saving is None
        text = couldnt_check_text("present_discount")
        assert "bill" in text and "clears" in text


def test_ended_commitment_needs_no_present_bill() -> None:
    gone = replace(CARRIED, ends_at=datetime(2026, 12, 1, tzinfo=UTC))
    e = _m24((gone,), _days("sp-c", "3", "3"), None)
    assert e.status != "couldnt_check" or e.reason_key != "couldnt_check:present_discount"


def test_carried_commitment_with_bill_moves_saving_by_both_discounts() -> None:
    """Saving = present at list + the bill's discount - (alternative at list + adj): the
    present's discount (mutation C) and the alternative's (mutation E) each show."""
    base = _m24((), (), None)
    got = _m24((CARRIED,), _days("sp-c", "1", "1"), BILL)
    assert base.saving is not None and got.saving is not None
    assert got.effective_month_usd is not None and got.list_month_usd is not None
    adj = got.effective_month_usd - got.list_month_usd
    assert adj < 0  # the carried plan covers part of the alternative
    want = base.saving.p50 + Decimal(-100) - adj
    assert abs(got.saving.p50 - want) < Decimal("0.05"), (got.saving.p50, want, adj)


def test_non_carried_commitment_with_bill_loses_the_freed_commitment() -> None:
    base = _m24((), (), None)
    got = _m24((NOT_CARRIED,), _days("sp-e", "3", "0"), BILL)
    assert base.saving is not None and got.saving is not None
    assert got.effective_month_usd is not None and got.list_month_usd is not None
    adj = got.effective_month_usd - got.list_month_usd
    assert adj > 0  # the freed commitment is lost: the alternative pays it
    want = base.saving.p50 + Decimal(-100) - adj
    assert abs(got.saving.p50 - want) < Decimal("0.05"), (got.saving.p50, want, adj)
