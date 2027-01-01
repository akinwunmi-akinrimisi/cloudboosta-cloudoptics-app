"""Plans and billing routes (PRD v2 4a, ADR-032). Off (``billing_enabled``), every one of them
answers 404 and nothing calls a provider. The workspace routes check the caller first, as every
workspace route does (sign-in, admin role, support read-only); the webhooks check nothing first.

- ``/v1/tenants/{t}/billing``: workspace admins only. The plan, band and limits; a hosted
  checkout (the server picks the catalogue price; the client names only plan, currency and
  interval); plan changes, cancel and resume; invoices.
- ``/v1/billing/webhooks/{stripe|paystack}``: the providers' webhooks. From the provider's
  published addresses only (``billing_webhook_check_ip``), signature checked on the raw body
  before any database work, stored once in the inbox (a duplicate is answered 200 and not
  processed again), 200 at once; ``billing.jobs`` does the rest.

Every outside call is made with no database connection held (``db.release`` / ``db.resume``,
ADR-029 section 8). A call that follows a change here (end a duplicate subscription, expire a
lapsed checkout, make a Paystack plan change, tell staff) is queued in the change's transaction
(``outbox``) and made after its commit.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import ConfigDict
from pydantic.alias_generators import to_camel
from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.billing import catalogue, jobs, outbox, service, state
from cloudoptics.billing.catalogue import RANK, Currency, Interval, PaidPlan, Plan
from cloudoptics.billing.providers import registry
from cloudoptics.billing.providers.base import (
    CheckoutRequest,
    CheckoutStarted,
    CheckoutTooLateError,
    ProviderError,
    Reading,
    RecordAge,
    SubscriptionReading,
)
from cloudoptics.billing.signatures import SignatureError
from cloudoptics.identity.deps import AdminAccess, Session
from cloudoptics.platform import db
from cloudoptics.platform.api import ApiModel, ApiProblem, client_ip, user_actor
from cloudoptics.platform.logs import reason_text
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

#: A webhook body larger than this is refused (Stripe's and Paystack's are a few kilobytes).
MAX_BODY = 256 * 1024
#: How old a previewed proration date may be when the change is confirmed (the amount shown is
#: then still the amount charged), and how far ahead of this server's clock.
PREVIEW_FRESH = 3600
PREVIEW_SKEW = 60

#: The event types each provider's plug-in reads; any other is stored as ignored, unread.
HANDLED: dict[str, tuple[str, ...]] = {
    "stripe": ("checkout.session.", "customer.subscription.", "invoice."),
    "paystack": ("charge.success", "subscription.", "invoice."),
}

INSERT_EVENT = text(
    "INSERT INTO billing_event (provider, dedup_key, event_type, object_ref, status, outcome) "
    "VALUES (:p, :k, :type, :ref, :status, :outcome) "
    "ON CONFLICT (provider, dedup_key) DO NOTHING RETURNING status"
)
CONNECTIONS_IN_USE = service.CONNECTIONS_IN_USE


def _require_on() -> None:
    if not get_settings().billing_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


async def billing_on(_: AdminAccess) -> None:
    """Workspace router dependency. The caller is checked first, as on every workspace route: no
    sign-in is 401, a member or viewer 403, a support session's write 403 ``support_read_only``.
    Then, with billing off, the route is 404 (it does not exist) and nothing else runs."""
    _require_on()


async def webhooks_on() -> None:
    """Webhook router dependency: with billing off, 404 before anything is read."""
    _require_on()


router = APIRouter(
    prefix="/v1/tenants/{tenant_id}/billing",
    tags=["billing"],
    dependencies=[Depends(billing_on)],
)
webhook_router = APIRouter(
    prefix="/v1/billing/webhooks", tags=["billing"], dependencies=[Depends(webhooks_on)]
)


# --- Models ----------------------------------------------------------------------------------


class PriceOut(ApiModel):
    """A flat price (never a share of spend or savings): a decimal string in the currency's
    minor unit, for the web to format only."""

    amount: str
    currency: Currency
    interval: Interval
    #: The design partners' launch price.
    partner: bool


Unavailable = Literal[
    "current",
    "deleting",
    "past_due",
    "ending",
    "change_scheduled",
    "change_pending",
    "below_band",
    "no_price",
]


class PlanOut(ApiModel):
    plan: Plan
    features: list[catalogue.Feature]
    prices: list[PriceOut]
    #: Why it cannot be chosen now (the API refuses it): ``current`` (the plan you have, or
    #: the one running to the end of its paid period), ``deleting`` (the workspace is being
    #: deleted), ``past_due`` (an invoice is unpaid), ``ending`` (the plan is set to end:
    #: keep it first, or choose again after its period ends), ``change_scheduled`` or
    #: ``change_pending`` (a change is waiting to start or being made), ``below_band`` (your
    #: spend band needs a bigger plan) or ``no_price`` (not sold in this currency yet).
    unavailable: Unavailable | None


class BandOut(ApiModel):
    """The spend band: the average of the last three full months of AWS spend, in US dollars
    (decimal string, rounded once to the cent, half to even)."""

    average_usd: str
    months: int
    plan: Plan
    #: The band needs a bigger plan than the one in use: nothing changes mid-month; from
    #: ``appliesFrom`` (the next cycle) plans below the band cannot be chosen.
    over: bool
    applies_from: date | None


class LimitsOut(ApiModel):
    #: ``None``: no limit.
    cloud_accounts: int | None
    cloud_accounts_used: int


class ChangeOut(ApiModel):
    plan: PaidPlan
    starts_at: datetime | None


class BillingOut(ApiModel):
    plan: Plan
    #: The plan whose features apply now (a downgraded or canceled plan is kept until the end
    #: of the period paid for; design partners have every feature).
    effective_plan: Plan
    status: state.Status
    provider: catalogue.ProviderName | None
    #: The currency prices are shown in: the subscription's, else the one asked for.
    currency: Currency
    interval: Interval | None
    period_end: datetime | None
    cancel_at_period_end: bool
    kept_plan: Plan | None
    kept_until: datetime | None
    #: Past due: the plan is kept until this time unless paid.
    past_due_until: datetime | None
    scheduled_change: ChangeOut | None
    #: A Paystack plan change is being made (its provider calls have not finished).
    change_pending: bool
    design_partner: bool
    design_partner_until: date | None
    naira_price_locked_until: datetime | None
    checkout_open: bool
    band: BandOut
    limits: LimitsOut
    plans: list[PlanOut]
    #: The prices are the placeholder catalogue (test mode; the founder has not set them).
    placeholder_prices: bool


#: A request field the API does not take is refused (422), never ignored: the client cannot name
#: an amount or a price (OWASP ASVS 5.0 2.2.1).
STRICT = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class CheckoutIn(ApiModel):
    model_config = STRICT

    plan: PaidPlan
    currency: Currency
    interval: Interval = "month"


class CheckoutOut(ApiModel):
    checkout_id: uuid.UUID
    #: The provider's hosted checkout page (Stripe or Paystack): redirect the browser there.
    url: str


class ChangeIn(ApiModel):
    model_config = STRICT

    plan: PaidPlan
    #: The proration date from the preview the admin confirmed (Stripe upgrades): the change
    #: is then charged exactly what was shown. Older than an hour: refused, preview again.
    proration_date: int | None = None


class PreviewIn(ApiModel):
    model_config = STRICT

    plan: PaidPlan


class PreviewOut(ApiModel):
    """What a plan change will do, shown before it is confirmed (WCAG 2.2 SC 3.3.4)."""

    plan: PaidPlan
    upgrade: bool
    #: ``now``: charged now and applied once paid (a Stripe upgrade); ``period_end``: nothing
    #: charged now, the new plan starts at ``startsAt`` (a downgrade, or any Paystack change).
    when: Literal["now", "period_end"]
    #: Charged now (Stripe's own invoice preview: the proration for the rest of the period).
    amount_due: str
    #: The new plan's price per interval.
    new_amount: str
    currency: Currency
    #: Send it back with the change, so the charge is the amount shown.
    proration_date: int | None
    starts_at: datetime | None


class InvoiceOut(ApiModel):
    provider: catalogue.ProviderName
    ref: str
    number: str | None
    status: Literal["draft", "open", "paid", "uncollectible", "void", "failed"]
    currency: Currency
    amount_due: str
    amount_paid: str
    period_start: datetime | None
    period_end: datetime | None
    issued_at: datetime


# --- Problems --------------------------------------------------------------------------------


def _conflict(code: str, title: str) -> ApiProblem:
    return ApiProblem(status.HTTP_409_CONFLICT, code, title)


def _deleting() -> ApiProblem:
    return _conflict(
        "deletion_scheduled", "This workspace is being deleted, so its plan cannot be changed."
    )


def _unavailable() -> ApiProblem:
    return ApiProblem(
        status.HTTP_502_BAD_GATEWAY,
        "payment_provider_unavailable",
        "The payment provider did not answer. Nothing was charged. Try again in a minute.",
    )


# --- Summary ---------------------------------------------------------------------------------


async def summary(
    session: Session, tenant_id: uuid.UUID, currency: Currency | None = None
) -> BillingOut:
    now = datetime.now(UTC)
    stored = await service.load(session, tenant_id)
    a = stored.account
    cat = service.cat()
    shown: Currency = stored.currency or currency or "USD"
    partner = service.design_partner(tenant_id, now.date())
    effective = service.effective_plan(stored, tenant_id, now)
    band = await service.band(session, now.date())
    over = RANK[band.plan] > RANK[effective]
    used = int((await session.execute(CONNECTIONS_IN_USE)).scalar_one())
    unlimited = "unlimited_cloud_accounts" in catalogue.FEATURES[effective]
    change = await service.scheduled_change(session)
    pending = await service.change_pending(session, now)
    opened = await service.open_checkout(session, now)
    deleting = await service.deletion_scheduled(session, tenant_id)
    live = state.live(a, now)
    ending = live and (a.cancel_at_period_end or a.status == "canceled")
    waiting: Unavailable | None = (
        "change_scheduled" if change else "change_pending" if pending else None
    )
    plans = []
    for plan in catalogue.PLANS:
        prices = []
        if plan != "free":
            for interval in catalogue.INTERVALS:
                price = cat.price(plan, shown, interval, partner=partner)
                if price is not None:
                    prices.append(
                        PriceOut(
                            amount=price.amount,
                            currency=price.currency,
                            interval=price.interval,
                            partner=price.partner,
                        )
                    )
        unavailable: Unavailable | None = None
        if plan == a.plan and live:
            unavailable = "current"
        elif deleting:
            unavailable = "deleting"
        elif a.status == "past_due":
            unavailable = "past_due"
        elif plan == "free":
            unavailable = None
        elif ending:
            unavailable = "ending"
        elif waiting is not None:
            unavailable = waiting
        elif RANK[plan] < RANK[band.plan]:
            unavailable = "below_band"
        elif not prices:
            unavailable = "no_price"
        plans.append(
            PlanOut(
                plan=plan,
                features=sorted(catalogue.FEATURES[plan]),
                prices=prices,
                unavailable=unavailable,
            )
        )
    until = get_settings().billing_design_partner_until
    return BillingOut(
        plan=a.plan,
        effective_plan=effective,
        status=a.status,
        provider=stored.provider,
        currency=shown,
        interval=stored.interval,
        period_end=a.period_end,
        cancel_at_period_end=a.cancel_at_period_end,
        kept_plan=a.kept_plan if a.kept_until and now < a.kept_until else None,
        kept_until=a.kept_until if a.kept_until and now < a.kept_until else None,
        past_due_until=a.due_since + service.grace() if a.due_since else None,
        scheduled_change=ChangeOut(plan=change.plan, starts_at=change.starts_at)
        if change
        else None,
        change_pending=pending,
        design_partner=partner,
        design_partner_until=date.fromisoformat(until) if partner and until else None,
        naira_price_locked_until=stored.price_locked_until,
        checkout_open=opened is not None and opened.kind == "checkout",
        band=BandOut(
            average_usd=str(band.average_usd),
            months=band.months,
            plan=band.plan,
            over=over,
            applies_from=service.next_cycle(stored, now.date()) if over else None,
        ),
        limits=LimitsOut(
            cloud_accounts=None if unlimited else catalogue.FREE_CLOUD_ACCOUNTS,
            cloud_accounts_used=used,
        ),
        plans=plans,
        placeholder_prices=cat.placeholder,
    )


@router.get("", response_model=BillingOut)
async def get_billing(
    access: AdminAccess,
    session: Session,
    currency: Currency | None = Query(default=None),  # noqa: B008 - FastAPI's own pattern
) -> BillingOut:
    return await summary(session, access.tenant_id, currency)


# --- Checkout --------------------------------------------------------------------------------


def _urls(checkout_id: uuid.UUID) -> tuple[str, str]:
    base = get_settings().app_url.rstrip("/")
    return f"{base}/settings/billing?checkout={checkout_id}", f"{base}/settings/billing"


@router.post("/checkout", response_model=CheckoutOut, status_code=status.HTTP_201_CREATED)
async def start_checkout(
    body: CheckoutIn, request: Request, access: AdminAccess, session: Session
) -> CheckoutOut:
    """Start a hosted checkout. The price is the catalogue's for the plan, currency and
    interval named (a design partner's launch price where one is set); nothing the client sends
    sets an amount.

    The checkout record fixes its provider request: its id is the idempotency key and its
    creation time sets Stripe's expiry, so a retry of it is the same request (STRIPE-IDEM). A
    checkout that reaches Stripe too late for that expiry (``CheckoutTooLateError``: this
    request was slow between the start of its transaction and the call, measured on the
    database's clock; nothing was sent) is logged, closed as failed and committed, and then one
    new checkout is started in its place, with every check again, a new id and so a new key:
    the old key is never sent again. Too late twice answers 502, as any other failure."""
    try:
        return await _start_checkout(body, request, access, session, replaces=None)
    except _LateCheckoutError as late:
        return await _start_checkout(body, request, access, session, replaces=late.checkout_id)


class _LateCheckoutError(Exception):
    """A checkout reached the provider too late; it is closed as failed (committed), and a new
    one is started in its place."""

    def __init__(self, checkout_id: uuid.UUID) -> None:
        super().__init__("checkout replaced")
        self.checkout_id = checkout_id


async def _start_checkout(
    body: CheckoutIn,
    request: Request,
    access: AdminAccess,
    session: Session,
    *,
    replaces: uuid.UUID | None,
) -> CheckoutOut:
    tenant_id = access.tenant_id
    now = datetime.now(UTC)
    stored = await service.lock(session, tenant_id)
    if await service.deletion_scheduled(session, tenant_id):
        raise _conflict(
            "deletion_scheduled", "This workspace is being deleted, so a plan cannot be bought."
        )
    if state.live(stored.account, now):
        raise _conflict(
            "already_subscribed", "This workspace already has a plan. Change the plan instead."
        )
    band = await service.band(session, now.date())
    if RANK[body.plan] < RANK[band.plan]:
        raise _conflict(
            "below_band", f"Your spend band needs the {band.plan.title()} plan or above."
        )
    partner = service.design_partner(tenant_id, now.date())
    price = service.cat().price(body.plan, body.currency, body.interval, partner=partner)
    if price is None:
        raise ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "no_price",
            "This plan is not sold in this currency yet.",
        )
    await service.expire_lapsed(session, now)
    current = await service.open_checkout(session, now)
    if current is not None:
        if (
            current.kind == "checkout"
            and current.status == "open"
            and current.price_ref == price.provider_ref
            and current.checkout_url
        ):
            return CheckoutOut(checkout_id=current.id, url=current.checkout_url)
        raise _conflict(
            "checkout_open",
            "Another checkout was started in the last 30 minutes. Finish it, or try again later.",
        )
    checkout_id = await service.insert_checkout(
        session, tenant_id, price, by=access.user.id, expires_at=now + service.CHECKOUT_TTL
    )
    record = await service.get_checkout(session, checkout_id)
    assert record is not None  # just inserted, in this transaction
    started_detail: dict[str, object] = {
        "plan": price.plan,
        "currency": price.currency,
        "interval": price.interval,
        "amount": price.amount,
        "partner": price.partner,
    }
    if replaces is not None:
        # One click, two starts: the first reached the provider too late and was never sent.
        started_detail["replaces"] = str(replaces)
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=user_actor(request, access.user.id),
        action="billing.checkout_started",
        target_type="billing_checkout",
        target_id=str(checkout_id),
        after=started_detail,
    )
    provider = registry.get(price.provider)
    success, cancel = _urls(checkout_id)
    started_with = CheckoutRequest(
        checkout_id=str(checkout_id),
        tenant_id=str(tenant_id),
        price=price,
        email=access.user.email if price.provider == "paystack" else None,
        customer_ref=stored.customer_ref if stored.provider == price.provider else None,
        success_url=success,
        cancel_url=cancel,
        created_at=record.created_at,
        # Read last, just before the release: from here the record ages on the monotonic clock.
        age=RecordAge.read(await service.checkout_age(session, checkout_id)),
    )
    queued = outbox.take(session)
    await db.release(session)
    # The checkout is sent first, straight after its record is committed, because its expiry
    # runs from the record. The queued calls (the lapsed checkouts' sessions expired at Stripe)
    # run after it: with jobs inline (development and tests; staging and production run queue
    # mode, where ``kick`` only queues them) each is a Stripe call of up to 30 s, which could use
    # up the time the checkout has to be sent in.
    try:
        started: CheckoutStarted | ProviderError = await provider.checkout.start(started_with)
    except ProviderError as exc:
        started = exc
    finally:
        try:
            await outbox.kick(queued)
        except Exception as exc:  # the rows are committed: the 5-minute sweep runs them
            log.warning(
                "billing: queued calls not run after checkout %s (%s)",
                checkout_id,
                type(exc).__name__,
            )
    await db.resume(session)
    if isinstance(started, ProviderError):
        await service.update_checkout(session, checkout_id, "failed")
        if isinstance(started, CheckoutTooLateError):
            log.warning(
                "billing: checkout %s not sent, %.1f s past the time it could be sent in",
                checkout_id,
                started.late,
            )
            if replaces is None:
                # Closed (committed) before the new one starts: if the new one's checks refuse,
                # this one must not stay ``starting`` and hold the workspace for 30 minutes.
                # The commit also ends this row's lock before the account lock is taken again.
                await db.release(session)
                await db.resume(session)
                raise _LateCheckoutError(checkout_id)
        await session.commit()
        raise _unavailable() from None
    # The local expiry is the provider's (Stripe's session ``expires_at``), so the checkout
    # lapses here when it can no longer be paid there (review S5).
    await service.update_checkout(
        session,
        checkout_id,
        "open",
        session_ref=started.session_ref,
        url=started.url,
        expires_at=started.expires_at,
    )
    return CheckoutOut(checkout_id=checkout_id, url=started.url)


@router.post("/checkout/{checkout_id}/refresh", response_model=BillingOut)
async def refresh_checkout(
    checkout_id: uuid.UUID, request: Request, access: AdminAccess, session: Session
) -> BillingOut:
    """Back from the hosted page: read the checkout from the provider now, instead of waiting
    for its webhook (the same checks apply)."""
    row = await service.get_checkout(session, checkout_id)
    if row is None:
        raise ApiProblem(status.HTTP_404_NOT_FOUND, "not_found", "Checkout not found")
    if row.session_ref and row.status in ("open", "paid"):
        provider = registry.get(row.provider)
        await db.release(session)
        try:
            reading = await provider.checkout.read(row.session_ref, str(row.id))
        except ProviderError:
            await db.resume(session)
            raise _unavailable() from None
        await db.resume(session)
        await service.apply_reading(
            session,
            provider.name,
            reading,
            actor=user_actor(request, access.user.id),
            tenant_id=access.tenant_id,
        )
        await _flush(session)
    return await summary(session, access.tenant_id)


async def _flush(session: Session) -> None:
    """Make the provider calls this request queued (``outbox``): after committing them, with no
    connection held; then the request's next transaction."""
    queued = outbox.take(session)
    if not queued:
        return
    await db.release(session)
    await outbox.kick(queued)
    await db.resume(session)


# --- Plan changes ----------------------------------------------------------------------------


async def _bound(session: Session, tenant_id: uuid.UUID) -> service.Stored:
    stored = await service.lock(session, tenant_id)
    a = stored.account
    if a.subscription_ref is None or stored.provider is None or a.status == "canceled":
        raise _conflict("not_subscribed", "This workspace has no paid plan to change.")
    if a.status not in state.LIVE_STATUSES:
        raise _conflict("not_subscribed", "This workspace has no paid plan to change.")
    return stored


async def _apply(
    request: Request, access: AdminAccess, session: Session, provider: str, *seen: object
) -> None:
    for reading in seen:
        if isinstance(reading, SubscriptionReading):
            await service.apply_reading(
                session,
                registry.get(provider).name,
                Reading(subscription=reading),
                actor=user_actor(request, access.user.id),
                tenant_id=access.tenant_id,
            )


def _pending() -> ApiProblem:
    return _conflict("change_pending", "A plan change is being made. Try again in a minute.")


async def _changeable(
    session: Session, tenant_id: uuid.UUID, plan: PaidPlan, now: datetime
) -> tuple[service.Stored, catalogue.Price, bool]:
    """The checks a plan change (and its preview) must pass: the account (locked), the
    catalogue price and whether it is an upgrade."""
    stored = await _bound(session, tenant_id)
    a = stored.account
    if await service.deletion_scheduled(session, tenant_id):
        raise _deleting()
    if a.status == "past_due":
        # A change while an invoice is unpaid could credit time that was never paid.
        raise _conflict("past_due", "An invoice is unpaid. Pay it first, then change the plan.")
    if a.cancel_at_period_end:
        raise _conflict("canceling", "This plan is set to end. Keep it first, then change it.")
    if plan == a.plan:
        raise _conflict("same_plan", "This workspace is already on this plan.")
    band = await service.band(session, now.date())
    if RANK[plan] < RANK[band.plan]:
        raise _conflict(
            "below_band", f"Your spend band needs the {band.plan.title()} plan or above."
        )
    if await service.scheduled_change(session) is not None:
        raise _conflict("change_scheduled", "A plan change is already waiting to start.")
    if await service.change_pending(session, now):
        raise _pending()
    assert stored.currency is not None and stored.interval is not None
    partner = service.design_partner(tenant_id, now.date())
    price = service.cat().price(plan, stored.currency, stored.interval, partner=partner)
    if price is None:
        raise ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "no_price",
            "This plan is not sold in this currency yet.",
        )
    return stored, price, RANK[plan] > RANK[a.plan]


@router.post("/change/preview", response_model=PreviewOut)
async def preview_change(body: PreviewIn, access: AdminAccess, session: Session) -> PreviewOut:
    """What a change will do, for the admin to confirm (WCAG 2.2 SC 3.3.4). A Stripe upgrade:
    Stripe's own invoice preview (the proration lines, charged now) and the proration date the
    change must then use. A downgrade, or any Paystack change: nothing now, the new price from
    the period end. Writes nothing."""
    tenant_id = access.tenant_id
    now = datetime.now(UTC)
    stored, price, upgrade = await _changeable(session, tenant_id, body.plan, now)
    a = stored.account
    if not upgrade or stored.provider != "stripe":
        return PreviewOut(
            plan=body.plan,
            upgrade=upgrade,
            when="period_end",
            amount_due=catalogue.amount_text(0, price.currency),
            new_amount=price.amount,
            currency=price.currency,
            proration_date=None,
            starts_at=a.period_end,
        )
    provider = registry.get(stored.provider)
    sub_ref = a.subscription_ref
    assert sub_ref is not None
    await db.release(session)
    try:
        current = await provider.subscriptions.fetch(sub_ref)
        preview = await provider.subscriptions.preview(current, price, upgrade=True)
    except ProviderError:
        await db.resume(session)
        raise _unavailable() from None
    await db.resume(session)
    return PreviewOut(
        plan=body.plan,
        upgrade=True,
        when="now",
        amount_due=catalogue.amount_text(preview.amount_minor, preview.currency),
        new_amount=price.amount,
        currency=preview.currency,
        proration_date=preview.proration_date,
        starts_at=now,
    )


@router.post("/change", response_model=BillingOut)
async def change_plan(
    body: ChangeIn, request: Request, access: AdminAccess, session: Session
) -> BillingOut:
    """Upgrade or downgrade. Stripe: an upgrade is charged now (the difference for the rest of
    the period, at the previewed proration date) and applies once paid; a downgrade applies to
    the next invoice and the higher plan is kept until the period ends. Paystack: the change
    starts on the next payment date; its calls are made by an outbox task after the commit
    (``billing.changes``), and the page shows it pending until they finish."""
    tenant_id = access.tenant_id
    now = datetime.now(UTC)
    stored, price, upgrade = await _changeable(session, tenant_id, body.plan, now)
    a = stored.account
    if body.proration_date is not None:
        clock = int(time.time())
        if not clock - PREVIEW_FRESH <= body.proration_date <= clock + PREVIEW_SKEW:
            raise _conflict(
                "preview_expired",
                "The price shown is out of date. Look at the change again, then confirm it.",
            )
    await service.expire_lapsed(session, now)
    if await service.open_checkout(session, now) is not None:
        raise _conflict("checkout_open", "Another payment step is in progress. Try again soon.")
    provider = registry.get(stored.provider)  # type: ignore[arg-type]
    sub_ref = a.subscription_ref
    assert sub_ref is not None
    paystack = provider.name == "paystack"
    # The guard row: the one-open-per-workspace index stops a second change running at once.
    # A Paystack change's guard has no expiry: it is open until its task finishes.
    guard = await service.insert_checkout(
        session,
        tenant_id,
        price,
        kind="change",
        by=access.user.id,
        expires_at=None if paystack else now + service.CHECKOUT_TTL,
    )
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=user_actor(request, access.user.id),
        action="billing.plan_change_requested",
        target_type="billing_account",
        target_id=str(tenant_id),
        before={"plan": a.plan},
        after={"plan": body.plan, "upgrade": upgrade},
    )
    if paystack:
        await outbox.enqueue(
            session, "change_plan", provider.name, sub_ref, "plan_change", checkout_id=guard
        )
        await _flush(session)
        return await summary(session, tenant_id)
    queued = outbox.take(session)
    await db.release(session)
    await outbox.kick(queued)
    try:
        current = await provider.subscriptions.fetch(sub_ref)
        change = await provider.subscriptions.change(
            current,
            price,
            upgrade=upgrade,
            key=f"change-{guard}",
            proration_date=body.proration_date if upgrade else None,
        )
    except ProviderError:
        await db.resume(session)
        await service.update_checkout(session, guard, "failed")
        await session.commit()
        raise _unavailable() from None
    await db.resume(session)
    await service.update_checkout(session, guard, "complete", subscription_ref=sub_ref)
    await _apply(request, access, session, provider.name, change.reading)
    await _flush(session)
    return await summary(session, tenant_id)


@router.post("/cancel", response_model=BillingOut)
async def cancel_plan(request: Request, access: AdminAccess, session: Session) -> BillingOut:
    """End the plan at the end of the period paid for (nothing is cut before then)."""
    stored = await _bound(session, access.tenant_id)
    if stored.account.cancel_at_period_end:
        return await summary(session, access.tenant_id)
    if await service.change_pending(session, datetime.now(UTC)):
        raise _pending()
    return await _set_cancel(request, access, session, stored, cancel=True)


@router.post("/resume", response_model=BillingOut)
async def resume_plan(request: Request, access: AdminAccess, session: Session) -> BillingOut:
    """Keep a plan that was set to end. Refused once the workspace's deletion is scheduled (its
    plan is ended when it is deleted, review B2)."""
    stored = await _bound(session, access.tenant_id)
    if await service.deletion_scheduled(session, access.tenant_id):
        raise _deleting()
    if not stored.account.cancel_at_period_end:
        return await summary(session, access.tenant_id)
    if await service.scheduled_change(session) is not None:
        raise _conflict("change_scheduled", "A plan change is waiting to start instead.")
    if await service.change_pending(session, datetime.now(UTC)):
        raise _pending()
    return await _set_cancel(request, access, session, stored, cancel=False)


async def _set_cancel(
    request: Request,
    access: AdminAccess,
    session: Session,
    stored: service.Stored,
    *,
    cancel: bool,
) -> BillingOut:
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="billing.cancel_requested" if cancel else "billing.resume_requested",
        target_type="billing_account",
        target_id=str(access.tenant_id),
    )
    provider = registry.get(stored.provider)  # type: ignore[arg-type]
    sub_ref = stored.account.subscription_ref
    assert sub_ref is not None
    await db.release(session)
    try:
        current = await provider.subscriptions.fetch(sub_ref)
        # One key per request (Stripe answers a reused key with its first response, so a key
        # shared by a cancel and a later resume made the second a no-op; review S6). Then the
        # subscription is read again: the page shows what the provider holds.
        key = f"{'cancel' if cancel else 'resume'}-{uuid.uuid4()}"
        await (
            provider.subscriptions.cancel(current, key=key)
            if cancel
            else provider.subscriptions.resume(current, key=key)
        )
        reading = await provider.subscriptions.fetch(sub_ref)
    except ProviderError:
        await db.resume(session)
        raise _unavailable() from None
    await db.resume(session)
    await _apply(request, access, session, provider.name, reading)
    await _flush(session)
    return await summary(session, access.tenant_id)


# --- Invoices --------------------------------------------------------------------------------


@router.get("/invoices", response_model=list[InvoiceOut])
async def list_invoices(access: AdminAccess, session: Session) -> list[InvoiceOut]:
    return [
        InvoiceOut(
            provider=r.provider,
            ref=r.ref,
            number=r.number,
            status=r.status,
            currency=r.currency,
            amount_due=catalogue.amount_text(int(r.amount_due_minor), r.currency),
            amount_paid=catalogue.amount_text(int(r.amount_paid_minor), r.currency),
            period_start=service.utc(r.period_start),
            period_end=service.utc(r.period_end),
            issued_at=r.issued_at.astimezone(UTC),
        )
        for r in await service.invoices(session)
    ]


# --- Webhooks --------------------------------------------------------------------------------


async def _read_capped(request: Request) -> bytes | None:
    """The raw body, read no further than ``MAX_BODY`` (None past it): a body sent without a
    length is never held whole in memory first."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@webhook_router.post("/{provider}", include_in_schema=False)
async def webhook(provider: catalogue.ProviderName, request: Request) -> JSONResponse:
    settings = get_settings()
    plugin = registry.get(provider)
    if settings.billing_webhook_check_ip:
        address = client_ip(request)
        if address not in settings.billing_webhook_ips(provider):
            # The address is logged, so a change to the provider's list shows at once (the
            # list is a setting: billing_stripe_webhook_ips, billing_paystack_webhook_ips).
            log.warning(
                "billing: a %s webhook from %s, not on its published list", provider, address
            )
            return JSONResponse({"detail": "Forbidden"}, status_code=status.HTTP_403_FORBIDDEN)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        return JSONResponse({"detail": "Too large"}, status_code=413)
    body = await _read_capped(request)
    if body is None:
        return JSONResponse({"detail": "Too large"}, status_code=413)
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        event = plugin.webhooks.verify(headers, body, int(time.time()))
    except SignatureError as exc:
        # OWASP ASVS 5.0 16.3.3: a refused webhook is logged (the reason only, no secret).
        log.warning("billing: %s webhook refused: %s", provider, reason_text(exc))
        refused = status.HTTP_400_BAD_REQUEST if provider == "stripe" else 401
        return JSONResponse({"detail": "Invalid signature"}, status_code=refused)
    handled = bool(event.object_ref) and event.event_type.startswith(HANDLED[provider])
    async with db.get_sessionmaker()() as session, session.begin():
        stored = (
            await session.execute(
                INSERT_EVENT,
                {
                    "p": provider,
                    "k": event.dedup_key,
                    "type": event.event_type,
                    "ref": event.object_ref,
                    "status": "pending" if handled else "ignored",
                    "outcome": None if handled else "not_billing",
                },
            )
        ).first()
    if stored is not None and handled:
        if settings.jobs_mode == "inline":
            await jobs.process_event(provider, event.dedup_key)
        else:
            try:
                from cloudoptics.platform.jobs import get_job_app

                await jobs.defer_event(get_job_app(), provider, event.dedup_key)
            except Exception as exc:
                # The event is stored; the sweep queues it within minutes.
                log.warning(
                    "billing: could not queue a %s event (%s)", provider, type(exc).__name__
                )
    return JSONResponse({"received": True})
