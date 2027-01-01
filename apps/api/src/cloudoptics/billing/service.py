"""Billing in the database (ADR-032 sections 4 to 6): the workspace's account, its checkouts and
invoices, the spend band, the plan limits, and applying what a provider said.

Every write here runs in the workspace's RLS scope, in one transaction, with the account row
locked (``FOR UPDATE``), so two events or requests for one workspace cannot interleave (OWASP
ASVS 5.0 2.3.3 and 2.3.4). Every change of plan or status is written to the audit log.

Nothing here calls a provider: the routes and the job read from the provider with no
connection held (ADR-029 section 8), then call ``apply_reading`` in a transaction. A provider
call that must follow (end a duplicate subscription, expire a lapsed Stripe checkout, tell
staff) is queued in the same transaction (``outbox``) and made after the commit.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.billing import catalogue, outbox, state
from cloudoptics.billing.catalogue import RANK, Currency, Interval, Plan, ProviderName
from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import (
    CheckoutReading,
    InvoiceReading,
    PaymentProvider,
    ProviderError,
    Reading,
    SubscriptionReading,
)
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

SYSTEM = Actor(type="system")
#: How long a checkout stays open here when its provider gives no expiry (Paystack, and the
#: moment before Stripe answers); a Stripe checkout lapses when its session expires at Stripe.
CHECKOUT_TTL = timedelta(minutes=30)

ENSURE_ACCOUNT = text(
    "INSERT INTO billing_account (tenant_id) VALUES (:t) ON CONFLICT (tenant_id) DO NOTHING"
)
ACCOUNT = text(
    "SELECT provider, currency, billing_interval, customer_ref, subscription_ref, item_ref, "
    "price_ref, plan, status, period_end, cancel_at_period_end, as_of, kept_plan, kept_until, "
    "due_since, price_locked_until FROM billing_account WHERE tenant_id = :t"
)
LOCK_ACCOUNT = text(
    "SELECT provider, currency, billing_interval, customer_ref, subscription_ref, item_ref, "
    "price_ref, plan, status, period_end, cancel_at_period_end, as_of, kept_plan, kept_until, "
    "due_since, price_locked_until FROM billing_account WHERE tenant_id = :t FOR UPDATE"
)
SAVE_ACCOUNT = text(
    "UPDATE billing_account SET provider = :provider, currency = :currency, "
    "billing_interval = :interval, customer_ref = :customer_ref, "
    "subscription_ref = :subscription_ref, item_ref = :item_ref, price_ref = :price_ref, "
    "plan = :plan, status = :status, period_end = :period_end, "
    "cancel_at_period_end = :cancel_at_period_end, as_of = :as_of, kept_plan = :kept_plan, "
    "kept_until = :kept_until, due_since = :due_since, "
    "price_locked_until = :price_locked_until, updated_at = now() WHERE tenant_id = :t"
)
OWNER = text("SELECT billing_owner(:provider, :kind, :ref)")
#: The change records a Paystack subscription may be a stray of (``billing_change_for``).
CHANGE_FOR = text(
    "SELECT tenant_id, id FROM billing_change_for(:provider, :customer, :price, :starts, :created)"
)
#: Whether a payment could still bind a Paystack subscription (``billing_payment_pending``).
PAYMENT_PENDING = text("SELECT billing_payment_pending(:provider, :customer, :price, :created)")
#: How long a checkout that lapsed here may still bind a subscription: the payer may have paid
#: on Paystack's page just before it lapsed, or after it, and Paystack retries an undelivered
#: webhook hourly for 72 hours (Paystack Webhooks, "Retries", read 31 Dec 2026). The 72 hours
#: run from the later of the lapse and the payment, when Verify Transaction names when it was
#: paid (``paid_at``); within them Verify says whether it was paid (``lapsed_unpaid``); after
#: them it holds nothing back (PR #228 review rounds 7 and 8, ADR-032 section 6).
LAPSED_MAY_BIND = timedelta(hours=72)
#: At most this many lapsed checkouts are asked of Verify Transaction per event, newest lapse
#: first; the rest are unknown, as an error is. Also how many that lapsed before the window are
#: listed, newest first (``billing_payment_lapsed``'s ``p_older``; PR #228 review round 8, S-1).
LAPSED_VERIFY_CAP = 20
#: The checkouts that lapsed here whose payment could still bind a Paystack subscription, with
#: the time each lapsed (``billing_payment_lapsed``): those that lapsed within the window, and
#: while the subscription is younger than it, the newest that lapsed before it (one paid since
#: may still bind).
PAYMENT_LAPSED = text(
    "SELECT id, session_ref, lapsed_at FROM billing_payment_lapsed(:provider, :customer, "
    ":price, :created, :since, :older)"
)
#: Per subscription, what Verify Transaction answered of each lapsed checkout it was asked
#: about: ``None``, its payment never binds it; else the time its 72 hours run from (the later
#: of the lapse and the payment). One not asked, or not answered, runs from its lapse.
Cleared = Mapping[str, Mapping[uuid.UUID, datetime | None]]
CHECKOUT = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "expires_at, created_at FROM billing_checkout WHERE id = :id"
)
#: A checkout's age in seconds on the database's clock alone: ``clock_timestamp()`` is the time
#: now (``now()`` would be the transaction's start, which ``created_at`` already is).
CHECKOUT_AGE = text(
    "SELECT extract(epoch FROM clock_timestamp() - created_at)::float8 "
    "FROM billing_checkout WHERE id = :id"
)
CHECKOUTS_OF_SUBSCRIPTION = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "expires_at, created_at FROM billing_checkout WHERE provider = :provider "
    "AND status IN ('paid', 'complete', 'scheduled') AND subscription_ref = :sub "
    "ORDER BY created_at DESC LIMIT 1"
)
OPEN_CHECKOUT = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "expires_at, created_at FROM billing_checkout WHERE status IN ('starting', 'open') "
    "AND (expires_at IS NULL OR expires_at > :now) ORDER BY created_at DESC LIMIT 1"
)
SCHEDULED_CHANGE = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "expires_at, created_at FROM billing_checkout WHERE kind = 'change' AND status = 'scheduled' "
    "ORDER BY created_at DESC LIMIT 1"
)
#: The write paths and the sweep lapse checkouts past their expiry (a read never writes).
EXPIRE_LAPSED = text(
    "UPDATE billing_checkout SET status = 'expired', updated_at = now() "
    "WHERE status IN ('starting', 'open') AND expires_at <= :now "
    "RETURNING id, provider, session_ref"
)
LAPSED_WORKSPACES = text(
    "SELECT DISTINCT tenant_id FROM billing_checkout "
    "WHERE status IN ('starting', 'open') AND expires_at <= :now LIMIT 200"
)
INSERT_CHECKOUT = text(
    "INSERT INTO billing_checkout (id, tenant_id, kind, provider, currency, billing_interval, "
    "plan, price_ref, amount_minor, partner, status, subscription_ref, starts_at, expires_at, "
    "created_by) VALUES (:id, :t, :kind, :provider, :currency, :interval, :plan, :price_ref, "
    ":amount, :partner, :status, :subscription_ref, :starts_at, :expires_at, :by)"
)
UPDATE_CHECKOUT = text(
    "UPDATE billing_checkout SET status = :status, "
    "session_ref = COALESCE(:session_ref, session_ref), "
    "checkout_url = COALESCE(:url, checkout_url), "
    "customer_ref = COALESCE(:customer_ref, customer_ref), "
    "subscription_ref = COALESCE(:subscription_ref, subscription_ref), "
    "expires_at = COALESCE(:expires_at, expires_at), updated_at = now() "
    "WHERE id = :id"
)
CHANGE_PENDING = text(
    "SELECT 1 FROM billing_checkout WHERE kind = 'change' AND status = 'starting' "
    "AND (expires_at IS NULL OR expires_at > :now) LIMIT 1"
)
#: What a deleted workspace leaves at its providers: its checkouts' and changes' references.
#: The workspace's own rows, by its id as well as by RLS (review round 2, nit 9).
CHECKOUTS_TO_END = text(
    "SELECT id, provider, status, kind, session_ref, subscription_ref FROM billing_checkout "
    "WHERE tenant_id = :t"
)
TOMBSTONE = text(
    "INSERT INTO billing_tombstone (provider, kind, ref, deletion_id) "
    "VALUES (:provider, :kind, :ref, :deletion) ON CONFLICT DO NOTHING"
)
TOMBSTONED = text(
    "SELECT deletion_id, created_at FROM billing_tombstone WHERE provider = :provider "
    "AND ((kind = 'subscription' AND ref = :sub) OR (kind = 'checkout' AND ref = :checkout) "
    "OR (kind = 'session' AND ref = :session)) LIMIT 1"
)
#: Whether our side ended (or owes the end of) a subscription: every end it makes is an
#: ``end_subscription`` task, kept 90 days (``outbox.KEEP_CLOSED``), longer than a payment's
#: candidate can be old (PR #228 review round 7, R7-1).
ENDED_HERE = text(
    "SELECT 1 FROM billing_task WHERE kind = 'end_subscription' AND provider = :provider "
    "AND ref = :sub LIMIT 1"
)
CLOSE_SCHEDULED = text(
    "UPDATE billing_checkout SET status = 'complete', updated_at = now() "
    "WHERE kind = 'change' AND status = 'scheduled' AND subscription_ref = :sub"
)
UPSERT_INVOICE = text(
    "INSERT INTO billing_invoice (tenant_id, provider, ref, number, status, currency, "
    "amount_due_minor, amount_paid_minor, period_start, period_end, issued_at, "
    "subscription_ref, as_of) VALUES (:t, :provider, :ref, :number, :status, :currency, :due, "
    ":paid, :period_start, :period_end, :issued_at, :subscription_ref, :as_of) "
    "ON CONFLICT (tenant_id, provider, ref) DO UPDATE SET number = EXCLUDED.number, "
    "status = EXCLUDED.status, amount_due_minor = EXCLUDED.amount_due_minor, "
    "amount_paid_minor = EXCLUDED.amount_paid_minor, as_of = EXCLUDED.as_of "
    "WHERE billing_invoice.as_of <= EXCLUDED.as_of"
)
INVOICES = text(
    "SELECT provider, ref, number, status, currency, amount_due_minor, amount_paid_minor, "
    "period_start, period_end, issued_at FROM billing_invoice "
    "ORDER BY issued_at DESC, ref LIMIT :limit"
)
#: The average of the last three full months of AWS spend (usage and purchases, after
#: discounts, before credits), over the months that have any.
SPEND = text(
    "SELECT COALESCE(sum(d.effective_cost_usd), 0) AS total, "
    "count(DISTINCT date_trunc('month', d.usage_date)) AS months "
    "FROM cost_daily d JOIN cloud_connection c ON c.id = d.connection_id "
    "WHERE c.provider = 'aws' AND d.charge_category IN ('Usage', 'Purchase') "
    "AND d.usage_date >= :start AND d.usage_date < :end"
)
CONNECTIONS_IN_USE = text("SELECT count(*) FROM cloud_connection WHERE status <> 'disconnected'")
LIMIT_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))")
DELETION_SCHEDULED = text(
    "SELECT 1 FROM data_deletion WHERE tenant_id = :t AND kind = 'tenant' "
    "AND status = 'scheduled' LIMIT 1"
)


@dataclass(frozen=True)
class Stored:
    account: state.Account
    provider: ProviderName | None = None
    currency: Currency | None = None
    interval: Interval | None = None
    customer_ref: str | None = None
    item_ref: str | None = None
    price_ref: str | None = None
    price_locked_until: datetime | None = None


@dataclass(frozen=True)
class CheckoutRow:
    id: uuid.UUID
    kind: str
    provider: ProviderName
    currency: Currency
    interval: Interval
    plan: catalogue.PaidPlan
    price_ref: str
    amount_minor: int
    partner: bool
    status: str
    session_ref: str | None
    checkout_url: str | None
    customer_ref: str | None
    subscription_ref: str | None
    starts_at: datetime | None
    created_at: datetime
    expires_at: datetime | None = None

    def lapsed(self, now: datetime) -> bool:
        """No longer payable here: expired, or open past its expiry."""
        if self.status == "expired":
            return True
        return (
            self.status in ("starting", "open")
            and self.expires_at is not None
            and self.expires_at <= now
        )


def _checkout(row: Any) -> CheckoutRow | None:
    if row is None:
        return None
    return CheckoutRow(
        id=row.id,
        kind=row.kind,
        provider=row.provider,
        currency=row.currency,
        interval=row.billing_interval,
        plan=row.plan,
        price_ref=row.price_ref,
        amount_minor=int(row.amount_minor),
        partner=row.partner,
        status=row.status,
        session_ref=row.session_ref,
        checkout_url=row.checkout_url,
        customer_ref=row.customer_ref,
        subscription_ref=row.subscription_ref,
        starts_at=utc(row.starts_at),
        created_at=row.created_at.astimezone(UTC),
        expires_at=utc(row.expires_at),
    )


def utc(value: datetime | None) -> datetime | None:
    """Times as read back in UTC (the session's time zone may be any), so a stored state and a
    provider's reading of the same state compare and print the same."""
    return value.astimezone(UTC) if value is not None else None


def _stored(row: Any) -> Stored:
    if row is None:
        return Stored(state.FREE)
    return Stored(
        account=state.Account(
            plan=row.plan,
            status=row.status,
            subscription_ref=row.subscription_ref,
            period_end=utc(row.period_end),
            cancel_at_period_end=row.cancel_at_period_end,
            as_of=utc(row.as_of),
            kept_plan=row.kept_plan,
            kept_until=utc(row.kept_until),
            due_since=utc(row.due_since),
        ),
        provider=row.provider,
        currency=row.currency,
        interval=row.billing_interval,
        customer_ref=row.customer_ref,
        item_ref=row.item_ref,
        price_ref=row.price_ref,
        price_locked_until=utc(row.price_locked_until),
    )


def cat() -> catalogue.Catalogue:
    return catalogue.load(get_settings().billing_catalogue_json)


async def load(session: AsyncSession, tenant_id: uuid.UUID) -> Stored:
    return _stored((await session.execute(ACCOUNT, {"t": tenant_id})).one_or_none())


async def lock(session: AsyncSession, tenant_id: uuid.UUID) -> Stored:
    """The account, created if needed, locked until the transaction ends."""
    await session.execute(ENSURE_ACCOUNT, {"t": tenant_id})
    return _stored((await session.execute(LOCK_ACCOUNT, {"t": tenant_id})).one())


async def save(session: AsyncSession, tenant_id: uuid.UUID, stored: Stored) -> None:
    a = stored.account
    await session.execute(
        SAVE_ACCOUNT,
        {
            "t": tenant_id,
            "provider": stored.provider,
            "currency": stored.currency,
            "interval": stored.interval,
            "customer_ref": stored.customer_ref,
            "subscription_ref": a.subscription_ref,
            "item_ref": stored.item_ref,
            "price_ref": stored.price_ref,
            "plan": a.plan,
            "status": a.status,
            "period_end": a.period_end,
            "cancel_at_period_end": a.cancel_at_period_end,
            "as_of": a.as_of,
            "kept_plan": a.kept_plan,
            "kept_until": a.kept_until,
            "due_since": a.due_since,
            "price_locked_until": stored.price_locked_until,
        },
    )


def grace() -> timedelta:
    """How long an unpaid plan is kept (founder decision D5, the setting)."""
    return timedelta(days=get_settings().billing_past_due_grace_days)


def _view(stored: Stored, now: datetime) -> dict[str, Any]:
    """What the audit log keeps of an account (no references beyond the subscription)."""
    a = stored.account
    return {
        "plan": a.plan,
        "status": a.status,
        "effectivePlan": state.effective_plan(a, now, grace()),
        "periodEnd": a.period_end.astimezone(UTC).isoformat() if a.period_end else None,
        "cancelAtPeriodEnd": a.cancel_at_period_end,
        "keptPlan": a.kept_plan,
        "subscription": a.subscription_ref,
    }


# --- Design partners, the band and the limits ------------------------------------------------


def design_partner(tenant_id: uuid.UUID, today: date) -> bool:
    """PRD section 7: design partners are free during beta. Listed in the setting, until its
    end date if one is set (founder decision D3)."""
    settings = get_settings()
    if tenant_id not in settings.design_partner_ids:
        return False
    until = settings.billing_design_partner_until
    return not until or today <= date.fromisoformat(until)


def effective_plan(stored: Stored, tenant_id: uuid.UUID, now: datetime) -> Plan:
    """The plan whose features and limits apply now: a design partner has every feature."""
    if design_partner(tenant_id, now.date()):
        return "scale"
    return state.effective_plan(stored.account, now, grace())


@dataclass(frozen=True)
class Band:
    average_usd: Decimal
    months: int
    plan: Plan


def _month_start(day: date, back: int = 0) -> date:
    month = day.month - 1 - back
    return date(day.year + month // 12, month % 12 + 1, 1)


async def band(session: AsyncSession, today: date) -> Band:
    """The spend band (PRD section 7: "3-month average"), in the session's workspace scope."""
    end = _month_start(today)
    row = (await session.execute(SPEND, {"start": _month_start(today, 3), "end": end})).one()
    months = int(row.months)
    average = catalogue.money(Decimal(row.total) / months) if months else Decimal("0.00")
    return Band(average_usd=average, months=months, plan=cat().band_for(average))


def next_cycle(stored: Stored, today: date) -> date:
    """When an over-band notice takes effect: the end of the period paid for, else the first
    of next month (PRD section 7: never mid-month)."""
    end = stored.account.period_end
    if end is not None and stored.account.status in state.LIVE_STATUSES:
        return end.date()
    return _month_start(today, -1)


class PlanLimitError(Exception):
    """The workspace's plan does not allow this."""


async def require_cloud_account_room(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """PRD section 7: Free includes one cloud account. Enforced where a connection is created,
    while billing is on; a transaction lock per workspace makes two requests at once count one
    after the other (ASVS 5.0 2.3.4). Nothing already connected is ever cut."""
    if not get_settings().billing_enabled:
        return
    await session.execute(LIMIT_LOCK, {"k": f"billing-limit:{tenant_id}"})
    plan = effective_plan(await load(session, tenant_id), tenant_id, datetime.now(UTC))
    if "unlimited_cloud_accounts" in catalogue.FEATURES[plan]:
        return
    used = int((await session.execute(CONNECTIONS_IN_USE)).scalar_one())
    if used >= catalogue.FREE_CLOUD_ACCOUNTS:
        raise PlanLimitError("cloud_accounts")


PLAN_LIMIT_TITLE = (
    "The Free plan includes one cloud account. Choose a plan in Settings, Plan and billing, "
    "to connect more."
)


async def ensure_cloud_account_room(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """``require_cloud_account_room`` as the API's answer: 403 ``plan_limit``."""
    from fastapi import status

    from cloudoptics.platform.api import ApiProblem

    try:
        await require_cloud_account_room(session, tenant_id)
    except PlanLimitError:
        log.info("billing: plan limit on cloud accounts reached")
        raise ApiProblem(status.HTTP_403_FORBIDDEN, "plan_limit", PLAN_LIMIT_TITLE) from None


async def live_subscription(session: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """A paid subscription that will charge again (deleting the workspace would orphan it)."""
    a = (await load(session, tenant_id)).account
    return a.status in state.LIVE_STATUSES and not a.cancel_at_period_end


async def deletion_scheduled(session: AsyncSession, tenant_id: uuid.UUID) -> bool:
    return (await session.execute(DELETION_SCHEDULED, {"t": tenant_id})).first() is not None


async def end_for_deletion(
    session: AsyncSession, tenant_id: uuid.UUID, deletion_id: uuid.UUID
) -> None:
    """Before a workspace's billing rows are erased (privacy, workspace deletion): queue the end
    of every subscription it has at a provider (its plan and any scheduled change) and the
    expiry of its open Stripe checkouts, and keep a tombstone of those references, so a later
    payment or renewal is recognised, ended and reported to staff (review round 1, B2). The
    calls are made after the commit, once billing is on; references only, no personal data."""
    stored = await load(session, tenant_id)
    ended: set[tuple[str, str]] = set()
    marks: set[tuple[str, str, str]] = set()
    if stored.provider is not None and stored.account.subscription_ref is not None:
        ended.add((stored.provider, stored.account.subscription_ref))
    for row in await session.execute(CHECKOUTS_TO_END, {"t": tenant_id}):
        marks.add((row.provider, "checkout", str(row.id)))
        if row.session_ref:
            marks.add((row.provider, "session", row.session_ref))
        if row.subscription_ref:
            marks.add((row.provider, "subscription", row.subscription_ref))
            if row.kind == "change" and row.status in ("starting", "scheduled"):
                ended.add((row.provider, row.subscription_ref))
        if row.status in ("starting", "open") and row.provider == "stripe" and row.session_ref:
            await outbox.enqueue(
                session, "expire_checkout", row.provider, row.session_ref, "workspace_deleted"
            )
    for provider, ref in sorted(ended):
        marks.add((provider, "subscription", ref))
        await outbox.enqueue(session, "end_subscription", provider, ref, "workspace_deleted")
    for provider, kind, ref in sorted(marks):
        await session.execute(
            TOMBSTONE, {"provider": provider, "kind": kind, "ref": ref, "deletion": deletion_id}
        )


# --- Checkouts -------------------------------------------------------------------------------


async def open_checkout(session: AsyncSession, now: datetime) -> CheckoutRow | None:
    """The workspace's open checkout: one not lapsed. Reads only (a lapsed one is marked
    expired by ``expire_lapsed``, on a write path or the sweep)."""
    return _checkout((await session.execute(OPEN_CHECKOUT, {"now": now})).one_or_none())


async def change_pending(session: AsyncSession, now: datetime) -> bool:
    """A plan change being made now (a Paystack change's task has not finished)."""
    return (await session.execute(CHANGE_PENDING, {"now": now})).first() is not None


async def expire_lapsed(session: AsyncSession, now: datetime) -> int:
    """Mark the workspace's lapsed checkouts expired and queue the expiry of their Stripe
    sessions (so one can no longer be paid there); returns how many."""
    rows = list(await session.execute(EXPIRE_LAPSED, {"now": now}))
    for row in rows:
        if row.provider == "stripe" and row.session_ref:
            await outbox.enqueue(
                session, "expire_checkout", row.provider, row.session_ref, "lapsed",
                checkout_id=row.id,
            )  # fmt: skip
    return len(rows)


async def scheduled_change(session: AsyncSession) -> CheckoutRow | None:
    return _checkout((await session.execute(SCHEDULED_CHANGE)).one_or_none())


async def get_checkout(session: AsyncSession, checkout_id: uuid.UUID) -> CheckoutRow | None:
    return _checkout((await session.execute(CHECKOUT, {"id": checkout_id})).one_or_none())


async def checkout_age(session: AsyncSession, checkout_id: uuid.UUID) -> float:
    """How many seconds ago the checkout was made, read on the database's clock, which stamped
    it (STRIPE-IDEM review S1): never against our host's clock."""
    return float((await session.execute(CHECKOUT_AGE, {"id": checkout_id})).scalar_one())


async def insert_checkout(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    price: catalogue.Price,
    *,
    kind: str = "checkout",
    status: str = "starting",
    by: uuid.UUID | None,
    subscription_ref: str | None = None,
    starts_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> uuid.UUID:
    checkout_id = uuid.uuid4()
    await session.execute(
        INSERT_CHECKOUT,
        {
            "id": checkout_id,
            "t": tenant_id,
            "kind": kind,
            "provider": price.provider,
            "currency": price.currency,
            "interval": price.interval,
            "plan": price.plan,
            "price_ref": price.provider_ref,
            "amount": price.amount_minor,
            "partner": price.partner,
            "status": status,
            "subscription_ref": subscription_ref,
            "starts_at": starts_at,
            "expires_at": expires_at,
            "by": by,
        },
    )
    return checkout_id


async def update_checkout(
    session: AsyncSession,
    checkout_id: uuid.UUID,
    status: str,
    *,
    session_ref: str | None = None,
    url: str | None = None,
    customer_ref: str | None = None,
    subscription_ref: str | None = None,
    expires_at: datetime | None = None,
) -> None:
    await session.execute(
        UPDATE_CHECKOUT,
        {
            "id": checkout_id,
            "status": status,
            "session_ref": session_ref,
            "url": url,
            "customer_ref": customer_ref,
            "subscription_ref": subscription_ref,
            "expires_at": expires_at,
        },
    )


# --- Applying what a provider said -----------------------------------------------------------


async def owner_of(
    session: AsyncSession, provider: ProviderName, reading: Reading
) -> uuid.UUID | None:
    """The workspace a reading belongs to: its checkout (our own reference), else the
    subscription bound to (or paid for by) one workspace, else (Stripe only) the customer. A
    Paystack customer is never asked: one person paying for two workspaces is one customer
    (review round 1, B1). Never anything a webhook body said."""
    keys: list[tuple[str, str | None]] = []
    if reading.checkout is not None:
        keys.append(("checkout", reading.checkout.checkout_id))
    if reading.subscription is not None:
        keys.append(("subscription", reading.subscription.subscription_ref))
    if reading.invoice is not None:
        keys.append(("subscription", reading.invoice.subscription_ref))
    if provider == "stripe":
        if reading.subscription is not None:
            keys.append(("customer", reading.subscription.customer_ref))
        if reading.invoice is not None:
            keys.append(("customer", reading.invoice.customer_ref))
    for kind, ref in keys:
        if ref:
            found = await _owner(session, provider, kind, ref)
            if found is not None:
                return found
    return None


async def _owner(session: AsyncSession, provider: str, kind: str, ref: str) -> uuid.UUID | None:
    found = (
        await session.execute(OWNER, {"provider": provider, "kind": kind, "ref": ref})
    ).scalar()
    return uuid.UUID(str(found)) if found is not None else None


@dataclass(frozen=True)
class Applied:
    tenant_id: uuid.UUID | None
    outcome: str


async def apply_reading(
    session: AsyncSession,
    provider: ProviderName,
    reading: Reading,
    *,
    actor: Actor = SYSTEM,
    tenant_id: uuid.UUID | None = None,
    cleared: Cleared | None = None,
) -> Applied:
    """Apply one reading in one transaction (the caller's). ``tenant_id``: the workspace the
    caller already knows (a request); a reading about another workspace is then refused. Calls
    to make afterwards are queued in the session (``outbox.take``). ``cleared``: what Verify
    Transaction said of lapsed checkouts before the transaction (``lapsed_unpaid``)."""
    owner = await owner_of(session, provider, reading)
    if owner is None:
        return Applied(None, await _without_workspace(session, provider, reading, cleared))
    if tenant_id is not None and owner != tenant_id:
        log.warning("billing: a %s reading belongs to another workspace", provider)
        return Applied(None, "other_workspace")
    if tenant_id is None:
        await scope(session, tenant_id=owner)  # a job: no scope yet (a request has its own)
    stored = await lock(session, owner)
    outcome = "unchanged"
    subscription = reading.subscription
    if reading.checkout is not None:
        outcome, chosen = await _apply_checkout(session, owner, provider, stored, reading, actor)
        if outcome.startswith("refused") or outcome == "awaiting_subscription":
            if reading.invoice is not None:
                await _record_invoice(session, owner, provider, reading.invoice)
            return Applied(owner, outcome)
        subscription = chosen or subscription
    if subscription is not None:
        outcome = await _apply_subscription(session, owner, provider, stored, subscription, actor)
    if reading.invoice is not None:
        await _record_invoice(session, owner, provider, reading.invoice)
        if outcome == "unchanged":
            outcome = "invoice"
    return Applied(owner, outcome)


async def changes_like(
    session: AsyncSession, provider: str, sub: SubscriptionReading
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """The plan changes (workspace id, change id) a Paystack subscription no workspace holds
    may be a stray of, by the rules a change reuses by (``billing_change_for``): at most two,
    since two alike are not ours to choose between."""
    if sub.period_end is None or sub.created_at is None:
        return []
    rows = await session.execute(
        CHANGE_FOR,
        {
            "provider": provider,
            "customer": sub.customer_ref,
            "price": sub.price.provider_ref,
            "starts": sub.period_end,
            "created": sub.created_at,
        },
    )
    return [(uuid.UUID(str(t)), uuid.UUID(str(c))) for t, c in rows]


def _lapsed_values(provider: str, sub: SubscriptionReading, now: datetime) -> dict[str, Any]:
    return {
        "provider": provider,
        "customer": sub.customer_ref,
        "price": sub.price.provider_ref,
        "created": sub.created_at,
        "since": now - LAPSED_MAY_BIND,
        "older": LAPSED_VERIFY_CAP,
    }


async def _verified(
    plugin: PaymentProvider, session_ref: str, checkout_id: uuid.UUID
) -> CheckoutReading | None:
    """A lapsed checkout as Verify Transaction answers now; ``None``: no answer (unknown)."""
    try:
        reading = await plugin.checkout.read(session_ref, str(checkout_id))
    except ProviderError as exc:
        log.warning("billing: a lapsed checkout was not verified (%s)", type(exc).__name__)
        return None
    return reading.checkout


async def lapsed_unpaid(
    provider: str, subs: Iterable[SubscriptionReading]
) -> dict[str, dict[uuid.UUID, datetime | None]]:
    """Per Paystack subscription, what Verify Transaction answers now of the checkouts that
    lapsed here whose payment could still bind it (``PAYMENT_LAPSED``). ``None``: its payment
    never binds it: not paid (Paystack makes a paid checkout's subscription after the charge,
    so a payment not made by now made none of the subscriptions already there), or paid by
    another customer (PR #228 review round 7, ADR-032 section 6). Paid by the subscription's
    customer, or by a payer the answer does not name: the time its 72 hours run from, the
    later of the lapse and the payment (``paid_at``; review round 8). One with no answer is
    not listed: it runs from its lapse (``payment_may_bind``).

    A subscription a workspace holds is skipped: no payment binds it (``_candidate``), so
    nothing is asked for it. At most ``LAPSED_VERIFY_CAP`` checkouts are asked per call,
    newest lapse first, and a count of the rest is logged (review round 8, S-1). Called with
    no transaction open: one short read, then the calls with no connection held (ADR-029
    section 8)."""
    subs = [s for s in subs if provider == "paystack" and s.created_at is not None]
    if not subs:
        return {}
    now = datetime.now(UTC)
    lapsed: dict[str, list[tuple[uuid.UUID, str, datetime]]] = {}
    async with get_sessionmaker()() as session, session.begin():
        for sub in subs:
            if await _owner(session, provider, "subscription", sub.subscription_ref) is not None:
                continue  # held: no payment's to bind, nothing to ask
            rows = await session.execute(PAYMENT_LAPSED, _lapsed_values(provider, sub, now))
            lapsed[sub.subscription_ref] = [(uuid.UUID(str(i)), str(r), at) for i, r, at in rows]
    wanted: dict[uuid.UUID, tuple[str, datetime]] = {}
    for found in lapsed.values():
        for checkout_id, session_ref, at in found:
            wanted.setdefault(checkout_id, (session_ref, at))
    newest = sorted(wanted.items(), key=lambda item: (item[1][1], str(item[0])), reverse=True)
    if len(newest) > LAPSED_VERIFY_CAP:
        log.warning(
            "billing: %d lapsed %s checkouts past the cap of %d were not verified",
            len(newest) - LAPSED_VERIFY_CAP,
            provider,
            LAPSED_VERIFY_CAP,
        )
    plugin = registry.get(provider)
    answers: dict[uuid.UUID, CheckoutReading | None] = {}
    for checkout_id, (session_ref, _) in newest[:LAPSED_VERIFY_CAP]:
        answers[checkout_id] = await _verified(plugin, session_ref, checkout_id)
    cleared: dict[str, dict[uuid.UUID, datetime | None]] = {}
    for sub in subs:
        if sub.subscription_ref not in lapsed:
            continue
        verdicts: dict[uuid.UUID, datetime | None] = {}
        for checkout_id, _, at in lapsed[sub.subscription_ref]:
            seen = answers.get(checkout_id)
            if seen is None:
                continue  # not asked, or no answer: unknown, it runs from its lapse
            paid = seen.status in ("paid", "complete")
            if not paid or (
                seen.customer_ref is not None and seen.customer_ref != sub.customer_ref
            ):
                verdicts[checkout_id] = None
            else:
                verdicts[checkout_id] = max(at, seen.paid_at) if seen.paid_at else at
        cleared[sub.subscription_ref] = verdicts
    return cleared


async def payment_may_bind(
    session: AsyncSession,
    provider: str,
    sub: SubscriptionReading,
    cleared: Cleared | None = None,
) -> bool:
    """Whether a payment could still bind this Paystack subscription (PR #228 review round 4,
    P5): a checkout on its plan, open (its payer not known yet) or paid by its customer, with
    no subscription yet and started before it was made. Paystack makes a paid checkout's
    subscription after the charge and charges every subscription at one time of day, so a
    payer's new purchase made on a change's start day looks like that change's stray until
    the payment binds it. Never a stray meanwhile: the event is tried again, the sweep looks
    again. Unknown (no creation time): it may.

    So may a checkout that lapsed here, for ``LAPSED_MAY_BIND`` from its lapse, or from its
    payment when Verify Transaction named a later one (review rounds 7 and 8), unless
    ``cleared`` (``lapsed_unpaid``, asked before the transaction) says its payment never binds
    this subscription. Not asked, or no answer: it runs from its lapse. After that it holds
    nothing back, nor for a subscription a workspace holds (no payment binds it)."""
    if sub.created_at is None:
        return True
    found = await session.execute(
        PAYMENT_PENDING,
        {
            "provider": provider,
            "customer": sub.customer_ref,
            "price": sub.price.provider_ref,
            "created": sub.created_at,
        },
    )
    if found.scalar():
        return True
    if await _owner(session, provider, "subscription", sub.subscription_ref) is not None:
        return False
    now = datetime.now(UTC)
    rows = await session.execute(PAYMENT_LAPSED, _lapsed_values(provider, sub, now))
    answers = (cleared or {}).get(sub.subscription_ref, {})
    for checkout_id, _, at in rows:
        runs_from = answers.get(uuid.UUID(str(checkout_id)), at)
        if runs_from is not None and runs_from > now - LAPSED_MAY_BIND:
            return True
    return False


async def _stray_of_change(
    session: AsyncSession, provider: str, sub: SubscriptionReading, cleared: Cleared | None = None
) -> str | None:
    """A Paystack subscription no workspace holds that a plan change made late (review round
    3, F2(c)): the same customer as the workspace's plan, on the change's plan, starting
    within a minute of its start date and created since it began (the rules the change itself
    reuses by), and exactly one change so (two of one payer's changes alike are not ours to
    choose between: the event is tried again and finally reported, ``event_failed``). A
    recorded change keeps its own subscription and this one is ended; so is a failed
    change's while the workspace's plan renews; if that plan will end, staff are told to
    check both. ``None``: not a stray, its change is still being made, or a payment could
    still bind it (review round 4, P5); the event is tried again."""
    rows = await changes_like(session, provider, sub)
    if len(rows) != 1:
        return None
    if await payment_may_bind(session, provider, sub, cleared):
        log.warning("billing: a %s subscription a payment may still bind is left to it", provider)
        return None
    tenant_id, checkout_id = rows[0]
    await scope(session, tenant_id=tenant_id)
    change = await get_checkout(session, checkout_id)
    if change is None or change.status == "starting":
        return None
    renewing = sub.status in state.LIVE_STATUSES and not sub.cancel_at_period_end
    if not renewing:
        return "duplicate_already_ended"
    account = (await load(session, tenant_id)).account
    plan_renews = (
        account.subscription_ref is not None
        and account.status in state.LIVE_STATUSES
        and not account.cancel_at_period_end
    )
    if change.status != "failed" or plan_renews:
        log.warning("billing: a change's stray %s subscription is ended", provider)
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=SYSTEM,
            action="billing.plan_change_duplicate_ended",
            target_type="billing_account",
            target_id=str(tenant_id),
            after={"plan": change.plan},
        )
        await outbox.enqueue(
            session, "end_subscription", provider, sub.subscription_ref, "duplicate_change"
        )
        return "duplicate_ended"
    await outbox.alert(
        session, "change_unknown", provider, sub.subscription_ref, checkout_id=checkout_id
    )
    return "change_unknown"


async def _without_workspace(
    session: AsyncSession, provider: str, reading: Reading, cleared: Cleared | None = None
) -> str:
    """A reading no workspace holds: a deleted workspace's (its tombstone), else not known yet
    ("unknown": the event is tried again, as an earlier one may make it known).

    For a deleted workspace, a subscription that would charge again is ended; a payment (a
    checkout paid, or an invoice paid since the deletion) is also reported to staff, who
    refund it (review round 1, B2)."""
    sub = reading.subscription
    seen = reading.checkout
    found = (
        await session.execute(
            TOMBSTONED,
            {
                "provider": provider,
                "sub": sub.subscription_ref if sub is not None else "",
                "checkout": seen.checkout_id if seen is not None else "",
                "session": seen.session_ref if seen is not None else "",
            },
        )
    ).first()
    if found is None:
        if provider == "paystack" and sub is not None:
            return await _stray_of_change(session, provider, sub, cleared) or "unknown"
        return "unknown"
    to_end: list[str] = []
    paid = False
    if seen is not None and seen.status in ("paid", "complete"):
        paid = True
        if seen.subscription_ref:
            to_end.append(seen.subscription_ref)
        else:
            # Only one on the plan paid for: never another workspace's (review round 2, 4(a)).
            chosen = await _candidate(session, provider, reading, seen.price_ref)
            if chosen is None:
                return "awaiting_subscription"
            to_end.append(chosen.subscription_ref)
    if sub is not None and sub.status in state.LIVE_STATUSES and not sub.cancel_at_period_end:
        to_end.append(sub.subscription_ref)
    inv = reading.invoice
    if inv is not None and inv.status == "paid" and inv.issued_at >= found.created_at:
        paid = True
    for ref in dict.fromkeys(to_end):
        log.warning("billing: a %s subscription of a deleted workspace is ended", provider)
        await session.execute(
            TOMBSTONE,
            {
                "provider": provider,
                "kind": "subscription",
                "ref": ref,
                "deletion": found.deletion_id,
            },
        )
        await outbox.enqueue(
            session,
            "end_subscription",
            provider,
            ref,
            "deleted_workspace" if paid else "workspace_deleted",
        )
    if paid:
        ref = to_end[0] if to_end else (inv.ref if inv is not None else "")
        await outbox.alert(session, "deleted_workspace", provider, ref)
    return "deleted_workspace"


async def _candidate(
    session: AsyncSession,
    provider: str,
    reading: Reading,
    price_ref: str | None,
    *,
    to_bind: bool = False,
) -> SubscriptionReading | None:
    """Paystack: the subscription a paid checkout created: the first of the payer's candidates
    (created at or after the payment, oldest first) on the checkout's plan that no workspace
    holds yet. One a workspace holds, this one included, was created by another payment: a
    payment creates a new subscription, and its checkout is complete once it binds one.

    ``to_bind`` (a payment binding its subscription): also never one that will not run (no
    longer live), nor one our records say our side ended or owes the end of: a deleted
    workspace's (its tombstone), or one with an ``end_subscription`` task (a change's
    duplicate, a refused payment's own): ended, so ``non-renewing``, or its end still owed, so
    still ``active``. A ``non-renewing`` one with neither is still bound: the payer can cancel
    on Paystack's own page before the payment is applied here, and that payment's
    subscription still covers the period paid for, so the plan ends at the period end (review
    round 7, R7-1; round 6 took ``non-renewing`` as "ours", and bound the next candidate:
    another workspace's purchase).

    Without ``to_bind`` (a refused or deleted workspace's payment, to end its subscription):
    the first, whatever our records say. It is that payment's own (ending it again does
    nothing); passing it over would name another workspace's purchase made after it."""
    for candidate in reading.candidates:
        if price_ref is not None and candidate.price.provider_ref != price_ref:
            continue
        ref = candidate.subscription_ref
        if await _owner(session, provider, "subscription", ref) is not None:
            continue
        if not to_bind:
            return candidate
        if candidate.status not in state.LIVE_STATUSES:
            continue
        left = await session.execute(
            TOMBSTONED, {"provider": provider, "sub": ref, "checkout": "", "session": ""}
        )
        if left.first() is not None:
            continue
        ended = await session.execute(ENDED_HERE, {"provider": provider, "sub": ref})
        if ended.first() is not None:
            continue
        return candidate
    return None


async def _apply_checkout(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    provider: ProviderName,
    stored: Stored,
    reading: Reading,
    actor: Actor,
) -> tuple[str, SubscriptionReading | None]:
    """A checkout the provider says was paid, expired or failed. Returns the outcome and, for
    Paystack, the subscription the payment created (to apply next)."""
    seen = reading.checkout
    assert seen is not None
    row = await get_checkout(session, uuid.UUID(seen.checkout_id))
    if row is None or row.provider != provider or row.session_ref != seen.session_ref:
        log.warning("billing: a %s checkout that is not this workspace's", provider)
        return "refused:checkout", None
    if row.status in ("complete", "scheduled"):
        return "unchanged", None
    paid = seen.status in ("paid", "complete")
    short = seen.currency != row.currency or seen.amount_minor != row.amount_minor
    if row.status == "refused":
        if paid and provider == "paystack" and row.subscription_ref is None:
            # Refused before its subscription existed: end it now it does.
            chosen = await _candidate(session, provider, reading, row.price_ref)
            reason = "amount_mismatch" if short else "second_subscription"
            ref = chosen.subscription_ref if chosen is not None else None
            return await _stop(session, provider, row, ref, reason), None
        return "unchanged", None
    if not paid:
        if seen.status in ("expired", "failed") and row.status in ("starting", "open"):
            await update_checkout(session, row.id, seen.status)
            return f"checkout_{seen.status}", None
        return "unchanged", None
    now = datetime.now(UTC)
    chosen = None
    own_ref = seen.subscription_ref
    if provider == "paystack":
        # The payment's own subscription, to end if it is refused: the deletion path's rule
        # (the first unheld candidate), never the binding one, which passes over what our
        # side ended and would name a purchase made after it (review round 7, R7-1).
        own = await _candidate(session, provider, reading, row.price_ref)
        own_ref = own.subscription_ref if own is not None else seen.subscription_ref
        chosen = await _candidate(session, provider, reading, row.price_ref, to_bind=True)
    sub_ref = chosen.subscription_ref if chosen is not None else seen.subscription_ref
    if short:
        # The provider charged something other than the price the server chose.
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=actor,
            action="billing.amount_mismatch",
            target_type="billing_checkout",
            target_id=str(row.id),
            before={"amount": row.amount_minor, "currency": row.currency},
            after={"amount": seen.amount_minor, "currency": seen.currency},
        )
        return await _stop(session, provider, row, own_ref, "amount_mismatch"), None
    if row.lapsed(now):
        # Paid after it lapsed here (a Paystack transaction never expires; a Stripe session
        # paid just before its expiry was asked for): honoured unless a plan is live already.
        live = state.live(stored.account, now)
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=actor,
            action="billing.late_payment",
            target_type="billing_checkout",
            target_id=str(row.id),
            after={"plan": row.plan, "honoured": not live},
        )
        if live and stored.account.subscription_ref != own_ref:
            return await _stop(session, provider, row, own_ref, "second_subscription"), None
    if provider == "paystack" and chosen is None:
        # Paystack creates the subscription after the charge: the event waits for it.
        await update_checkout(session, row.id, "paid", customer_ref=seen.customer_ref)
        return "awaiting_subscription", None
    await update_checkout(
        session,
        row.id,
        "complete" if sub_ref else "paid",
        customer_ref=seen.customer_ref,
        subscription_ref=sub_ref,
    )
    return "checkout_paid", chosen


async def _stop(
    session: AsyncSession,
    provider: ProviderName,
    row: CheckoutRow,
    sub_ref: str | None,
    reason: str,
) -> str:
    """Refuse a paid checkout: the subscription it created is ended at the provider and staff
    are told (a refund is theirs to give). A Paystack subscription not created yet: the event
    waits for it (``awaiting_subscription``), and is ended when it is read."""
    await update_checkout(session, row.id, "refused", subscription_ref=sub_ref)
    if sub_ref is None:
        return "awaiting_subscription" if provider == "paystack" else f"refused:{reason}"
    log.warning("billing: a %s checkout refused (%s)", provider, reason)
    await outbox.enqueue(session, "end_subscription", provider, sub_ref, reason, checkout_id=row.id)
    await outbox.alert(session, reason, provider, sub_ref, checkout_id=row.id)
    return f"refused:{reason}"


async def _apply_subscription(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    provider: ProviderName,
    stored: Stored,
    seen: SubscriptionReading,
    actor: Actor,
) -> str:
    checkout = _checkout(
        (
            await session.execute(
                CHECKOUTS_OF_SUBSCRIPTION, {"provider": provider, "sub": seen.subscription_ref}
            )
        ).one_or_none()
    )
    # Bound only through this workspace's own checkout, and only at the price it chose (a
    # subscription at another plan or amount than the one paid for is never taken: it is
    # ended and staff are told).
    from_checkout = checkout is not None and checkout.price_ref == seen.price.provider_ref
    if checkout is not None and not from_checkout and checkout.kind == "checkout":
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=actor,
            action="billing.price_mismatch",
            target_type="billing_checkout",
            target_id=str(checkout.id),
            before={"price": checkout.price_ref},
            after={"price": seen.price.provider_ref},
        )
        return await _stop(session, provider, checkout, seen.subscription_ref, "price_mismatch")
    fact = state.Fact(
        subscription_ref=seen.subscription_ref,
        status=seen.status,
        plan=seen.price.plan,
        period_end=seen.period_end,
        cancel_at_period_end=seen.cancel_at_period_end,
        as_of=seen.as_of,
        from_checkout=from_checkout,
        due_since=seen.due_since,
    )
    before = stored
    settled = state.settle(stored.account, seen.as_of)
    result = state.apply(settled, fact)
    if result.reason == "second_subscription":
        if checkout is not None and checkout.kind == "change":
            return "scheduled"  # a Paystack plan change waiting for the paid period to end
        log.warning("billing: a second %s subscription for one workspace", provider)
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=actor,
            action="billing.duplicate_subscription",
            target_type="billing_subscription",
            target_id=seen.subscription_ref,
            after={"plan": seen.price.plan, "status": seen.status},
        )
        if checkout is not None:
            return await _stop(
                session, provider, checkout, seen.subscription_ref, "second_subscription"
            )
        return "second_subscription"
    if result.reason not in ("applied", "unchanged") and settled == stored.account:
        return result.reason
    bound = result.account.subscription_ref == seen.subscription_ref
    after = stored
    if bound:
        newly = before.account.subscription_ref != seen.subscription_ref
        price = seen.price
        locked = stored.price_locked_until
        if newly:
            locked = None
            if price.currency == "NGN" and price.interval == "year":
                # PRD section 7: naira prices are fixed for 12 months on annual plans.
                months = cat().naira_lock_months
                locked = seen.as_of + timedelta(days=round(months * 365.25 / 12))
            await session.execute(CLOSE_SCHEDULED, {"sub": seen.subscription_ref})
        after = Stored(
            account=result.account,
            provider=provider,
            currency=price.currency,
            interval=price.interval,
            customer_ref=seen.customer_ref,
            item_ref=seen.item_ref,
            price_ref=price.provider_ref,
            price_locked_until=locked,
        )
    else:
        after = replace(stored, account=result.account)
    if after == before:
        return result.reason
    await save(session, tenant_id, after)
    now = datetime.now(UTC)
    if _view(after, now) == _view(before, now):
        return "unchanged"  # a newer read of the same state (only ``as_of`` moved)
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="billing.plan_changed",
        target_type="billing_account",
        target_id=str(tenant_id),
        before=_view(before, now),
        after=_view(after, now),
    )
    return result.reason if result.reason != "unchanged" else "settled"


async def _record_invoice(
    session: AsyncSession, tenant_id: uuid.UUID, provider: ProviderName, inv: InvoiceReading
) -> None:
    await session.execute(
        UPSERT_INVOICE,
        {
            "t": tenant_id,
            "provider": provider,
            "ref": inv.ref,
            "number": inv.number,
            "status": inv.status,
            "currency": inv.currency,
            "due": inv.amount_due_minor,
            "paid": inv.amount_paid_minor,
            "period_start": inv.period_start,
            "period_end": inv.period_end,
            "issued_at": inv.issued_at,
            "subscription_ref": inv.subscription_ref,
            "as_of": datetime.now(UTC),
        },
    )


async def invoices(session: AsyncSession, limit: int = 100) -> list[Any]:
    return list((await session.execute(INVOICES, {"limit": limit})).all())


def higher_than(plan: Plan, other: Plan) -> bool:
    return RANK[plan] > RANK[other]
