"""Billing in the database (ADR-032 sections 4 to 6): the workspace's account, its checkouts and
invoices, the spend band, the plan limits, and applying what a provider said.

Every write here runs in the workspace's RLS scope, in one transaction, with the account row
locked (``FOR UPDATE``), so two events or requests for one workspace cannot interleave (OWASP
ASVS 5.0 2.3.3 and 2.3.4). Every change of plan or status is written to the audit log.

Nothing here calls a provider: the routes and the job read from the provider with no
connection held (ADR-029 section 8), then call ``apply_reading`` in a transaction.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.billing import catalogue, state
from cloudoptics.billing.catalogue import RANK, Currency, Interval, Plan, ProviderName
from cloudoptics.billing.providers.base import (
    CheckoutReading,
    InvoiceReading,
    Reading,
    SubscriptionReading,
)
from cloudoptics.platform.db import scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

SYSTEM = Actor(type="system")
#: A checkout older than this can no longer be paid (Stripe's minimum ``expires_at``) and no
#: longer blocks a new one.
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
CHECKOUT = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "created_at FROM billing_checkout WHERE id = :id"
)
CHECKOUTS_OF_SUBSCRIPTION = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "created_at FROM billing_checkout WHERE provider = :provider "
    "AND status IN ('paid', 'complete', 'scheduled') AND (subscription_ref = :sub "
    "OR (subscription_ref IS NULL AND customer_ref = :customer AND price_ref = :price)) "
    "ORDER BY created_at DESC LIMIT 1"
)
OPEN_CHECKOUT = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "created_at FROM billing_checkout WHERE status IN ('starting', 'open') "
    "ORDER BY created_at DESC LIMIT 1"
)
SCHEDULED_CHANGE = text(
    "SELECT id, kind, provider, currency, billing_interval, plan, price_ref, amount_minor, "
    "partner, status, session_ref, checkout_url, customer_ref, subscription_ref, starts_at, "
    "created_at FROM billing_checkout WHERE kind = 'change' AND status = 'scheduled' "
    "ORDER BY created_at DESC LIMIT 1"
)
EXPIRE_OLD_CHECKOUTS = text(
    "UPDATE billing_checkout SET status = 'expired', updated_at = now() "
    "WHERE status IN ('starting', 'open') AND created_at < :before"
)
INSERT_CHECKOUT = text(
    "INSERT INTO billing_checkout (id, tenant_id, kind, provider, currency, billing_interval, "
    "plan, price_ref, amount_minor, partner, status, subscription_ref, starts_at, created_by) "
    "VALUES (:id, :t, :kind, :provider, :currency, :interval, :plan, :price_ref, :amount, "
    ":partner, :status, :subscription_ref, :starts_at, :by)"
)
UPDATE_CHECKOUT = text(
    "UPDATE billing_checkout SET status = :status, "
    "session_ref = COALESCE(:session_ref, session_ref), "
    "checkout_url = COALESCE(:url, checkout_url), "
    "customer_ref = COALESCE(:customer_ref, customer_ref), "
    "subscription_ref = COALESCE(:subscription_ref, subscription_ref), updated_at = now() "
    "WHERE id = :id"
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


def _view(stored: Stored, now: datetime) -> dict[str, Any]:
    """What the audit log keeps of an account (no references beyond the subscription)."""
    a = stored.account
    return {
        "plan": a.plan,
        "status": a.status,
        "effectivePlan": state.effective_plan(a, now),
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
    return state.effective_plan(stored.account, now)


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


# --- Checkouts -------------------------------------------------------------------------------


async def open_checkout(session: AsyncSession, now: datetime) -> CheckoutRow | None:
    """The workspace's open checkout, after expiring any older than ``CHECKOUT_TTL``."""
    await session.execute(EXPIRE_OLD_CHECKOUTS, {"before": now - CHECKOUT_TTL})
    return _checkout((await session.execute(OPEN_CHECKOUT)).one_or_none())


async def scheduled_change(session: AsyncSession) -> CheckoutRow | None:
    return _checkout((await session.execute(SCHEDULED_CHANGE)).one_or_none())


async def get_checkout(session: AsyncSession, checkout_id: uuid.UUID) -> CheckoutRow | None:
    return _checkout((await session.execute(CHECKOUT, {"id": checkout_id})).one_or_none())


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
        },
    )


# --- Applying what a provider said -----------------------------------------------------------


async def owner_of(
    session: AsyncSession, provider: ProviderName, reading: Reading
) -> uuid.UUID | None:
    """The workspace a reading belongs to: its checkout (our own reference), else the
    subscription or customer bound to (or paid for by) one workspace. Never anything a webhook
    body said."""
    keys: list[tuple[str, str | None]] = []
    if reading.checkout is not None:
        keys.append(("checkout", reading.checkout.checkout_id))
    if reading.subscription is not None:
        keys.append(("subscription", reading.subscription.subscription_ref))
        keys.append(("customer", reading.subscription.customer_ref))
    if reading.invoice is not None:
        keys.append(("subscription", reading.invoice.subscription_ref))
        keys.append(("customer", reading.invoice.customer_ref))
    for kind, ref in keys:
        if ref:
            found = (
                await session.execute(OWNER, {"provider": provider, "kind": kind, "ref": ref})
            ).scalar()
            if found is not None:
                return uuid.UUID(str(found))
    return None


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
) -> Applied:
    """Apply one reading in one transaction (the caller's). ``tenant_id``: the workspace the
    caller already knows (a request); a reading about another workspace is then refused."""
    owner = await owner_of(session, provider, reading)
    if owner is None:
        return Applied(None, "unknown")
    if tenant_id is not None and owner != tenant_id:
        log.warning("billing: a %s reading belongs to another workspace", provider)
        return Applied(None, "other_workspace")
    if tenant_id is None:
        await scope(session, tenant_id=owner)  # a job: no scope yet (a request has its own)
    stored = await lock(session, owner)
    outcome = "unchanged"
    if reading.checkout is not None:
        outcome = await _apply_checkout(session, owner, provider, reading.checkout, actor)
        if outcome.startswith("refused"):
            return Applied(owner, outcome)
    if reading.subscription is not None:
        outcome = await _apply_subscription(
            session, owner, provider, stored, reading.subscription, actor
        )
    if reading.invoice is not None:
        await _record_invoice(session, owner, provider, reading.invoice)
        if outcome == "unchanged":
            outcome = "invoice"
    return Applied(owner, outcome)


async def _apply_checkout(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    provider: ProviderName,
    seen: CheckoutReading,
    actor: Actor,
) -> str:
    row = await get_checkout(session, uuid.UUID(seen.checkout_id))
    if row is None or row.provider != provider or row.session_ref != seen.session_ref:
        log.warning("billing: a %s checkout that is not this workspace's", provider)
        return "refused:checkout"
    if row.status in ("complete", "refused", "scheduled"):
        return "unchanged"
    if seen.status in ("paid", "complete"):
        if seen.currency != row.currency or seen.amount_minor != row.amount_minor:
            # The provider charged something other than the price the server chose.
            await update_checkout(session, row.id, "refused")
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
            return "refused:amount"
        await update_checkout(
            session,
            row.id,
            "complete" if seen.subscription_ref else "paid",
            customer_ref=seen.customer_ref,
            subscription_ref=seen.subscription_ref,
        )
        return "checkout_paid"
    if seen.status in ("expired", "failed") and row.status in ("starting", "open"):
        await update_checkout(session, row.id, seen.status)
        return f"checkout_{seen.status}"
    return "unchanged"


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
                CHECKOUTS_OF_SUBSCRIPTION,
                {
                    "provider": provider,
                    "sub": seen.subscription_ref,
                    "customer": seen.customer_ref,
                    "price": seen.price.provider_ref,
                },
            )
        ).one_or_none()
    )
    # Bound only through this workspace's own checkout, and only at the price it chose (a
    # subscription at another plan or amount than the one paid for is never taken).
    from_checkout = checkout is not None and checkout.price_ref == seen.price.provider_ref
    if checkout is not None and from_checkout and checkout.subscription_ref is None:
        await update_checkout(
            session, checkout.id, "complete", subscription_ref=seen.subscription_ref
        )
    fact = state.Fact(
        subscription_ref=seen.subscription_ref,
        status=seen.status,
        plan=seen.price.plan,
        period_end=seen.period_end,
        cancel_at_period_end=seen.cancel_at_period_end,
        as_of=seen.as_of,
        from_checkout=from_checkout,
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
