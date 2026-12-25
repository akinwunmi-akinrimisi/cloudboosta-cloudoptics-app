"""The billing state machine (PRD v2 4a, ADR-032 section 4): pure, so every combination is tested.

A workspace's billing account is ``free``, ``trialing``, ``active``, ``past_due`` or ``canceled``.
It moves only on a *fact*: the state of one provider subscription, read from the provider's API
(never from a webhook body), stamped with when it was read. The rules under test:

- a fact older than the newest one applied changes nothing (out of order: the newest wins);
- a fact about a subscription the workspace is not bound to changes nothing, unless it comes
  from a checkout this workspace started (that binds it), and never while another subscription
  of the workspace is still live (no second subscription);
- the same fact twice is the same state (duplicates);
- nothing a fact does cuts features before the end of the period already paid for, except
  non-payment (Stripe ``unpaid`` and ``paused``, ``incomplete_expired``);
- ``settle`` turns a canceled account free once its period is over.
"""

from __future__ import annotations

import itertools
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from cloudoptics.billing import state
from cloudoptics.billing.state import Account, Fact

T0 = datetime(2027, 2, 1, tzinfo=UTC)
PERIOD_END = T0 + timedelta(days=30)
LIVE = ("trialing", "active", "past_due")


def fact(
    status: state.ProviderStatus = "active",
    *,
    ref: str = "sub_1",
    plan: state.PaidPlan = "starter",
    minutes: int = 1,
    period_end: datetime | None = PERIOD_END,
    cancel: bool = False,
    checkout: bool = False,
) -> Fact:
    return Fact(
        subscription_ref=ref,
        status=status,
        plan=plan,
        period_end=period_end,
        cancel_at_period_end=cancel,
        as_of=T0 + timedelta(minutes=minutes),
        from_checkout=checkout,
    )


def bound(status: state.Status = "active", plan: state.Plan = "starter", **kw: object) -> Account:
    base = Account(
        plan=plan,
        status=status,
        subscription_ref="sub_1",
        period_end=PERIOD_END,
        cancel_at_period_end=False,
        as_of=T0,
    )
    return replace(base, **kw)  # type: ignore[arg-type]


# --- Binding ---------------------------------------------------------------------------------


def test_free_account_binds_only_a_subscription_from_its_own_checkout() -> None:
    free = state.FREE
    out = state.apply(free, fact(checkout=False))
    assert out.reason == "other_subscription" and out.account == free
    out = state.apply(free, fact(checkout=True))
    assert out.reason == "applied"
    assert (out.account.status, out.account.plan, out.account.subscription_ref) == (
        "active",
        "starter",
        "sub_1",
    )


def test_a_webhook_for_another_workspaces_subscription_changes_nothing() -> None:
    """Workspace A is bound to sub_A. A verified fact about sub_B (another workspace's, reached
    through a forged or misrouted event) is not from A's checkout: refused."""
    account = bound(subscription_ref="sub_A")
    for status in state.PROVIDER_STATUSES:
        out = state.apply(account, fact(status, ref="sub_B", minutes=5))
        assert out.account == account and out.reason == "other_subscription"


def test_incomplete_checkout_subscription_does_not_bind() -> None:
    out = state.apply(state.FREE, fact("incomplete", checkout=True))
    assert out.account == state.FREE and out.reason == "incomplete"


@pytest.mark.parametrize("status", ["canceled", "revoked", "ended"])
def test_a_checkout_subscription_already_over_when_first_read_binds_nothing(
    status: state.ProviderStatus,
) -> None:
    # Found by mutation testing: a subscription that has already ended gives no plan and takes
    # no binding, whatever paid time it once had (the workspace stays as it was).
    for account in (state.FREE, bound("canceled", period_end=T0 - timedelta(days=1))):
        out = state.apply(account, fact(status, ref="sub_9", checkout=True, minutes=5))
        assert out.account == account and out.reason == "other_subscription"


@pytest.mark.parametrize("status", LIVE)
def test_no_second_subscription_while_one_is_live(status: state.Status) -> None:
    account = bound(status)
    out = state.apply(account, fact("active", ref="sub_2", checkout=True, minutes=5))
    assert out.account == account and out.reason == "second_subscription"


def test_second_subscription_refused_while_canceled_period_runs_then_allowed_after() -> None:
    account = bound("canceled")
    during = fact("active", ref="sub_2", checkout=True, minutes=5)
    assert state.apply(account, during).reason == "second_subscription"
    after = fact("active", ref="sub_2", checkout=True, minutes=60 * 24 * 31)
    out = state.apply(account, after)
    assert out.reason == "applied" and out.account.subscription_ref == "sub_2"


# --- Ordering and duplicates -----------------------------------------------------------------


def test_stale_fact_changes_nothing() -> None:
    account = bound("canceled", as_of=T0 + timedelta(minutes=10))
    out = state.apply(account, fact("active", minutes=5))
    assert out.account == account and out.reason == "stale"


def test_same_fact_twice_is_the_same_state() -> None:
    once = state.apply(state.FREE, fact(checkout=True)).account
    twice = state.apply(once, fact(checkout=True))
    assert twice.account == once and twice.reason == "unchanged"


LIFECYCLE = [
    fact("active", checkout=True, minutes=1),
    fact("past_due", minutes=2),
    fact("active", minutes=3, plan="growth"),
    fact("active", minutes=4, plan="growth", cancel=True),
    fact("canceled", minutes=5, plan="growth"),
]


def _run(facts: list[Fact]) -> Account:
    account = state.FREE
    for f in facts:
        account = state.apply(account, f).account
    return account


def test_every_order_and_duplication_of_a_lifecycle_ends_as_the_in_order_run() -> None:
    """Out-of-order and duplicate delivery: each fact is read from the provider when processed,
    so the newest read wins whatever order the events came in. A fact about the subscription
    before the checkout fact bound it is not ours yet and is dropped; delivered again (Stripe and
    Paystack retry, the sweep re-reads) after the binding, every order ends where the in-order
    run ends."""
    expected = _run(LIFECYCLE)
    assert (expected.status, expected.plan) == ("canceled", "growth")
    for order in itertools.permutations(LIFECYCLE):
        assert _run([*order, *order]) == expected, order
        if order[0] is LIFECYCLE[0]:
            assert _run(list(order)) == expected, order
    rng = random.Random(7)  # noqa: S311 - a fixed seed, for a repeatable test
    for _ in range(200):
        seq = [rng.choice(LIFECYCLE) for _ in range(12)]
        seq.insert(0, LIFECYCLE[0])
        seq.append(LIFECYCLE[-1])
        result = _run(seq)
        assert result.status == "canceled" and result.as_of == LIFECYCLE[-1].as_of


# --- Status mapping and no mid-period cuts ---------------------------------------------------


@pytest.mark.parametrize("status", state.PROVIDER_STATUSES)
@pytest.mark.parametrize("current", [*LIVE, "canceled", "free"])
def test_every_status_from_every_state(status: state.ProviderStatus, current: str) -> None:
    """Exhaustive: each provider status applied to each account state (bound subscription)."""
    account = bound(current) if current != "free" else replace(state.FREE, subscription_ref="sub_1")  # type: ignore[arg-type]
    before = state.effective_plan(account, T0 + timedelta(minutes=2))
    out = state.apply(account, fact(status, minutes=2))
    after = out.account
    assert after.status in state.STATUSES
    expected = {
        "trialing": "trialing",
        "active": "active",
        "past_due": "past_due",
        "canceled": "canceled",
        "revoked": "canceled",
        "incomplete": account.status,
        "ended": "free",
    }[status]
    assert after.status == expected
    now = T0 + timedelta(minutes=3)
    if status in ("past_due", "canceled", "active", "trialing"):
        # Never a cut before the period paid for ends (a downgrade keeps the old plan).
        assert state.RANK[state.effective_plan(after, now)] >= state.RANK[before]
    if status in ("revoked", "ended"):
        assert state.effective_plan(after, now) == "free"


def test_canceled_keeps_features_until_the_period_ends_then_settles_free() -> None:
    account = state.apply(bound("active", plan="growth"), fact("canceled", plan="growth")).account
    assert state.effective_plan(account, PERIOD_END - timedelta(seconds=1)) == "growth"
    assert state.effective_plan(account, PERIOD_END) == "free"
    assert state.settle(account, PERIOD_END - timedelta(seconds=1)) == account
    settled = state.settle(account, PERIOD_END)
    assert (settled.status, settled.plan) == ("free", "free")
    assert settled.subscription_ref == "sub_1"  # a later fact about it still applies


def test_downgrade_keeps_the_higher_plan_until_the_paid_period_ends() -> None:
    account = bound("active", plan="scale")
    later_period = PERIOD_END + timedelta(days=30)
    out = state.apply(account, fact("active", plan="starter", period_end=later_period)).account
    assert out.plan == "starter"
    assert state.effective_plan(out, PERIOD_END - timedelta(seconds=1)) == "scale"
    assert state.effective_plan(out, PERIOD_END) == "starter"
    assert state.settle(out, PERIOD_END).kept_plan is None


def test_upgrade_applies_at_once() -> None:
    out = state.apply(bound("active", plan="starter"), fact("active", plan="growth")).account
    assert state.effective_plan(out, T0 + timedelta(minutes=2)) == "growth"


def test_non_payment_revokes_now_but_a_later_payment_restores() -> None:
    account = bound("past_due", plan="growth")
    revoked = state.apply(account, fact("revoked", plan="growth", minutes=2)).account
    assert state.effective_plan(revoked, T0 + timedelta(minutes=3)) == "free"
    settled = state.settle(revoked, T0 + timedelta(minutes=3))
    paid = state.apply(settled, fact("active", plan="growth", minutes=4)).account
    assert (paid.status, state.effective_plan(paid, T0 + timedelta(minutes=5))) == (
        "active",
        "growth",
    )


def test_past_due_keeps_the_plan() -> None:
    out = state.apply(bound("active", plan="growth"), fact("past_due", plan="growth")).account
    assert out.status == "past_due"
    assert state.effective_plan(out, T0 + timedelta(minutes=2)) == "growth"


def test_past_due_keeps_the_plan_only_for_the_grace_period() -> None:
    """Paystack does not retry a failed subscription charge ("attention" can last for ever), so
    an unpaid plan is kept for ``PAST_DUE_GRACE`` from the first past-due fact, then is free."""
    first = state.apply(bound("active", plan="growth"), fact("past_due", plan="growth")).account
    again = state.apply(first, fact("past_due", plan="growth", minutes=60 * 24 * 5)).account
    assert again.due_since == first.due_since == T0 + timedelta(minutes=1)
    end = T0 + timedelta(minutes=1) + state.PAST_DUE_GRACE
    assert state.effective_plan(again, end - timedelta(seconds=1)) == "growth"
    assert state.effective_plan(again, end) == "free"
    paid = state.apply(again, fact("active", plan="growth", minutes=60 * 24 * 20)).account
    assert paid.due_since is None
    assert state.effective_plan(paid, end + timedelta(days=1)) == "growth"


def test_a_cancel_without_a_period_end_keeps_the_period_already_known() -> None:
    """A disabled Paystack subscription may carry no ``next_payment_date``: the period the
    customer already paid for still ends when it was going to."""
    out = state.apply(bound("active"), fact("canceled", period_end=None)).account
    assert (out.status, out.period_end) == ("canceled", PERIOD_END)
    assert state.effective_plan(out, PERIOD_END - timedelta(seconds=1)) == "starter"
    assert state.effective_plan(out, PERIOD_END) == "free"


# --- Provider statuses -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stripe", "expected"),
    [
        ("trialing", "trialing"),
        ("active", "active"),
        ("past_due", "past_due"),
        ("canceled", "canceled"),
        ("unpaid", "revoked"),
        ("paused", "revoked"),
        ("incomplete", "incomplete"),
        ("incomplete_expired", "ended"),
    ],
)
def test_stripe_statuses(stripe: str, expected: str) -> None:
    assert state.from_stripe(stripe) == expected


@pytest.mark.parametrize(
    ("paystack", "expected", "cancel"),
    [
        ("active", "active", False),
        ("non-renewing", "active", True),
        ("attention", "past_due", False),
        ("completed", "canceled", False),
        ("cancelled", "canceled", False),
    ],
)
def test_paystack_statuses(paystack: str, expected: str, cancel: bool) -> None:
    assert state.from_paystack(paystack) == (expected, cancel)


@pytest.mark.parametrize("unknown", ["", "ACTIVE", "deleted", "pending"])
def test_unknown_statuses_are_refused(unknown: str) -> None:
    with pytest.raises(state.UnknownStatusError):
        state.from_stripe(unknown)
    with pytest.raises(state.UnknownStatusError):
        state.from_paystack(unknown)
