"""The billing state machine (ADR-032 section 4). Pure: no database, no clock, no provider.

An ``Account`` is a workspace's billing state: ``free``, ``trialing``, ``active``, ``past_due``
or ``canceled``. It changes only through ``apply`` with a ``Fact``: the state of one provider
subscription as read from the provider's own API when the event was processed (never the
webhook's body), stamped ``as_of`` with the time of that read. Because each fact is a fresh read,
the newest read is the truth, whatever order the provider's events arrived in (Stripe: "Stripe
doesn't guarantee the delivery of events in the order that they're generated"), and the same
fact applied twice changes nothing.

Guards, in order (each returns the account unchanged, with a reason):

1. ``stale``: the fact is older than the newest fact applied.
2. ``other_subscription``: the fact is about a subscription this workspace is not bound to and
   did not come from a checkout this workspace started. A workspace is bound to a subscription
   only through its own checkout, so another workspace's subscription can never move it.
3. ``incomplete``: a first payment not made yet (Stripe ``incomplete``) binds nothing.
4. ``other_subscription`` again: a checkout's subscription that is over (canceled, revoked,
   ended, or set to end with its period already over) binds nothing and is no duplicate: it is
   an earlier subscription of this workspace, such as the old one after a plan change.
5. ``second_subscription``: a checkout's live subscription while the workspace's bound one is
   still live (trialing, active, past due, or set to end with paid time left): never two at
   once. The caller stops the duplicate at the provider and tells staff (review round 1, S5).

Features are never cut before the end of the period already paid for (PRD section 7: "going
over a band never cuts features mid-month"): ``past_due`` keeps the plan, ``canceled`` keeps it
until ``period_end``, and a downgrade keeps the higher plan (``kept_plan``) until the end of the
period paid at its price. Non-payment is different: Stripe says to revoke access when a
subscription is ``unpaid`` (and a ``paused`` or ``incomplete_expired`` one is not paid for), so
``revoked`` and ``ended`` take effect at once.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, get_args

from cloudoptics.billing.catalogue import RANK, PaidPlan, Plan, higher

__all__ = ["RANK", "PaidPlan", "Plan"]

Status = Literal["free", "trialing", "active", "past_due", "canceled"]
STATUSES: tuple[Status, ...] = get_args(Status)
LIVE_STATUSES: frozenset[str] = frozenset({"trialing", "active", "past_due"})
#: How long an unpaid plan is kept, from when the provider says the payment failed. Stripe moves
#: a subscription it cannot charge on to ``unpaid`` or ``canceled`` itself (its retry settings);
#: Paystack does not retry ("Subscriptions aren't retried") and leaves it in ``attention``.
#: Founder decision D5: the default of the setting ``billing_past_due_grace_days``.
PAST_DUE_GRACE = timedelta(days=14)

#: A provider subscription's status, normalised (``from_stripe``, ``from_paystack``):
#: ``canceled`` ends at the period end; ``revoked`` ends now (non-payment), keeping the binding
#: so a later payment restores it; ``ended`` never started (no paid time); ``incomplete`` is a
#: first payment still to be made.
ProviderStatus = Literal[
    "trialing", "active", "past_due", "canceled", "revoked", "ended", "incomplete"
]
PROVIDER_STATUSES: tuple[ProviderStatus, ...] = get_args(ProviderStatus)

Reason = Literal[
    "applied",
    "unchanged",
    "stale",
    "other_subscription",
    "second_subscription",
    "incomplete",
]


class UnknownStatusError(ValueError):
    """A provider status this code does not know: refused, nothing changes (fail closed)."""


@dataclass(frozen=True)
class Account:
    plan: Plan
    status: Status
    subscription_ref: str | None = None
    period_end: datetime | None = None
    cancel_at_period_end: bool = False
    #: When the newest fact applied was read from the provider.
    as_of: datetime | None = None
    #: A downgraded plan kept until the end of the period paid at its price.
    kept_plan: Plan | None = None
    kept_until: datetime | None = None
    #: When the payment failed, as the provider reports it (the grace period runs from here).
    due_since: datetime | None = None


FREE = Account(plan="free", status="free")


@dataclass(frozen=True)
class Fact:
    subscription_ref: str
    status: ProviderStatus
    plan: PaidPlan
    period_end: datetime | None
    cancel_at_period_end: bool
    as_of: datetime
    #: The subscription was created by a checkout this workspace started (our reference on it).
    from_checkout: bool = False
    #: For a past-due subscription, when the provider says the payment failed (Stripe: the start
    #: of the unpaid period; Paystack: the most recent invoice's creation). ``None`` if unknown.
    due_since: datetime | None = None


@dataclass(frozen=True)
class Outcome:
    account: Account
    reason: Reason


_STRIPE: dict[str, ProviderStatus] = {
    "trialing": "trialing",
    "active": "active",
    "past_due": "past_due",
    "canceled": "canceled",
    # Stripe: "Revoke access to your product when the subscription is unpaid"; a paused one
    # creates no invoices (trial ended without a payment method).
    "unpaid": "revoked",
    "paused": "revoked",
    "incomplete": "incomplete",
    # "the initial payment on the subscription failed ... These subscriptions don't bill".
    "incomplete_expired": "ended",
}
_PAYSTACK: dict[str, tuple[ProviderStatus, bool]] = {
    "active": ("active", False),
    # "currently active, but we won't be charging it on the next payment date".
    "non-renewing": ("active", True),
    # "still active, but there was an issue while trying to charge the customer's card".
    "attention": ("past_due", False),
    "completed": ("canceled", False),
    "cancelled": ("canceled", False),
}


def from_stripe(status: str) -> ProviderStatus:
    try:
        return _STRIPE[status]
    except KeyError:
        raise UnknownStatusError(status) from None


def from_paystack(status: str) -> tuple[ProviderStatus, bool]:
    """The status and whether it cancels at the period end."""
    try:
        return _PAYSTACK[status]
    except KeyError:
        raise UnknownStatusError(status) from None


def _paid_time_left(account: Account, at: datetime) -> bool:
    return account.period_end is not None and at < account.period_end


def live(account: Account, at: datetime) -> bool:
    """The account has a subscription still running at ``at``: a live status (unless it was set
    to end and its period is over), or canceled with paid time left."""
    if account.status in LIVE_STATUSES:
        return not (account.cancel_at_period_end and not _paid_time_left(account, at))
    return account.status == "canceled" and _paid_time_left(account, at)


def _fact_live(fact: Fact) -> bool:
    """The subscription the fact reads is still running when it was read."""
    if fact.status not in LIVE_STATUSES:
        return False
    return not (
        fact.cancel_at_period_end and fact.period_end is not None and fact.as_of >= fact.period_end
    )


def apply(account: Account, fact: Fact) -> Outcome:
    if account.as_of is not None and fact.as_of < account.as_of:
        return Outcome(account, "stale")
    if fact.subscription_ref != account.subscription_ref:
        if not fact.from_checkout:
            return Outcome(account, "other_subscription")
        if fact.status == "incomplete":
            return Outcome(account, "incomplete")
        if not _fact_live(fact):
            return Outcome(account, "other_subscription")
        if account.subscription_ref is not None and live(account, fact.as_of):
            return Outcome(account, "second_subscription")
        account = replace(account, subscription_ref=fact.subscription_ref, kept_plan=None,
                          kept_until=None)  # fmt: skip
    new = _next(account, fact)
    return Outcome(new, "unchanged" if new == account else "applied")


def _next(account: Account, fact: Fact) -> Account:
    if fact.status == "incomplete":
        return replace(account, as_of=fact.as_of)
    if fact.status == "ended":
        return replace(FREE, subscription_ref=account.subscription_ref, as_of=fact.as_of)
    kept_plan, kept_until = account.kept_plan, account.kept_until
    current = account.plan if live(account, fact.as_of) else "free"
    if RANK[fact.plan] < RANK[current] and _paid_time_left(account, fact.as_of):
        # A downgrade: the period already paid for keeps the higher plan.
        kept_plan = higher(current, kept_plan or "free")
        kept_until = account.period_end
    if fact.status == "revoked":
        return replace(
            account,
            plan=fact.plan,
            status="canceled",
            period_end=fact.as_of,
            cancel_at_period_end=False,
            as_of=fact.as_of,
            kept_plan=None,
            kept_until=None,
            due_since=None,
        )
    status: Status = fact.status  # trialing, active, past_due or canceled
    due_since = None
    if status == "past_due":
        if fact.due_since is not None:
            # The provider's failure time, never later than the read that reports it.
            due_since = min(fact.due_since, fact.as_of)
        elif account.status == "past_due" and account.due_since is not None:
            due_since = account.due_since
        else:
            due_since = fact.as_of
    return replace(
        account,
        plan=fact.plan,
        status=status,
        # A canceled Paystack subscription may carry no next payment date: the period the
        # customer already paid for still ends when it was going to.
        period_end=fact.period_end if fact.period_end is not None else account.period_end,
        cancel_at_period_end=fact.cancel_at_period_end,
        as_of=fact.as_of,
        kept_plan=kept_plan,
        kept_until=kept_until,
        due_since=due_since,
    )


def settle(account: Account, now: datetime) -> Account:
    """At ``now``: an account whose subscription is over (canceled, or set to end, with its paid
    time over) is free, keeping its binding so a later fact about the same subscription, such as
    a late payment or a renewal, still applies; a kept plan whose period is over is dropped."""
    if account.kept_until is not None and now >= account.kept_until:
        account = replace(account, kept_plan=None, kept_until=None)
    if account.status != "free" and not live(account, now):
        account = replace(FREE, subscription_ref=account.subscription_ref, as_of=account.as_of)
    return account


def effective_plan(account: Account, now: datetime, grace: timedelta = PAST_DUE_GRACE) -> Plan:
    """The plan whose features the workspace has at ``now`` (before any design-partner
    override, which ``limits`` adds). ``grace``: how long an unpaid plan is kept (the setting)."""
    plan: Plan = "free"
    overdue = account.due_since is not None and now >= account.due_since + grace
    if live(account, now) and not (account.status == "past_due" and overdue):
        plan = account.plan
    if (
        account.kept_plan is not None
        and account.kept_until is not None
        and now < account.kept_until
    ):
        plan = higher(plan, account.kept_plan)
    return plan
