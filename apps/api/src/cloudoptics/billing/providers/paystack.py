"""Paystack (naira), in test mode only (ADR-032; docs read 25 Dec 2026 at docs-v2.paystack.com,
paystack.com/docs answering 403 to automated reads).

- Checkout: Initialize Transaction with the catalogue plan code (``plan`` "would invalidate the
  value provided in amount") and our own reference, then Paystack's hosted page (PCI DSS SAQ
  A: card details never reach us). Paying it subscribes the customer to the plan. Amounts are
  in kobo (the naira's subunit, x100). Paystack documents no expiry for an initialized
  transaction: a checkout that lapsed here can still be paid, and the service handles that.
- Who a payment belongs to: Paystack keeps one customer per email, so one payer can hold the
  subscriptions of several workspaces, and it creates the subscription after the charge. A
  verified charge therefore names its *candidates*: the payer's live subscriptions created at
  or after the payment, made with the payment's card authorization and first charging again
  about one billing period after it (``NEXT_PAYMENT``), oldest first; the service binds the
  first on the checkout's plan that still charges, that no workspace holds and that no deleted
  workspace left (review round 1, B1; round 2, 4(a); round 6, R6-c). A charge that is not one
  of our checkouts (a renewal) is not read further: the renewal arrives as the subscription's
  ``invoice.update``. The payer's list is read to its last page or not at all: one that runs
  past ``MAX_PAGES`` is unknown (review round 6, R6-b).
- Webhooks: with a ``whsec_`` signing secret configured, ``Paystack-Signature`` only; without
  one, the ``x-paystack-signature`` Paystack sends while the integration has a secret key
  (``signatures.verify_paystack``; review round 6). Both are checked on the raw body. The body
  only names the object to read: a transaction is checked with Verify Transaction ("verify the
  status and amount of the transaction before you give value"), a subscription is fetched.
- Plan changes: Paystack has no in-place change; "pass a start_date parameter ... when you
  want to switch a customer to a different plan" (Subscriptions guide). The current
  subscription is disabled first (so the customer can never be charged twice; founder decision
  D6, still open) and a new one on the new plan starts on its next payment date: a change
  applies at the next cycle, with no proration. The change runs as an outbox task and may be
  retried, so before creating, a subscription already created for it (same customer, plan
  and start date, created since the change began) is reused; if creating fails, the old one is
  enabled again (review round 1, S4).
- Ending a subscription (a duplicate, or a deleted workspace's) disables it: "non-renewing",
  so it is never charged again.
- Paystack has no idempotency keys; a transaction reference is unique, so starting the same
  checkout twice cannot charge twice.
- The addresses webhooks come from are the setting ``billing_paystack_webhook_ips``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlsplit

from cloudoptics.billing import catalogue, signatures, state
from cloudoptics.billing.providers import http
from cloudoptics.billing.providers.base import (
    CheckoutReading,
    CheckoutRequest,
    CheckoutStarted,
    CheckoutStatus,
    Ended,
    InvoiceReading,
    InvoiceStatus,
    PaymentProvider,
    PlanChange,
    PlanPreview,
    ProviderError,
    Reading,
    RefusedReadingError,
    SubscriptionReading,
    WebhookEvent,
)
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

API = "https://api.paystack.co"
CHECKOUT_HOSTS = frozenset({"checkout.paystack.com"})
#: Our checkout reference: "co-" and the checkout id (Paystack allows only ``-``, ``.``, ``=``
#: and alphanumerics in a reference).
REFERENCE = re.compile(r"co-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_ANY_REFERENCE = re.compile(r"[A-Za-z0-9.=-]{1,100}")
_SUBSCRIPTION = re.compile(r"SUB_[A-Za-z0-9]{1,64}")
_CUSTOMER = re.compile(r"CUS_[A-Za-z0-9]{1,64}")
_INVOICE = re.compile(r"INV_[A-Za-z0-9]{1,64}")
_TOKEN = re.compile(r"[A-Za-z0-9]{1,64}")
_INTERVAL = {"monthly": "month", "annually": "year"}
_TRANSACTION_STATUS: dict[str, CheckoutStatus] = {
    "success": "paid",
    "failed": "failed",
    "reversed": "failed",
    "abandoned": "open",
    "ongoing": "open",
    "pending": "open",
    "processing": "open",
    "queued": "open",
}
_INVOICE_STATUS: dict[str, InvoiceStatus] = {
    "success": "paid",
    "pending": "open",
    "attention": "failed",
    "failed": "failed",
}
#: Subscriptions still running (``non-renewing``: running to its period end, never charged again).
LIVE_SUBSCRIPTION = ("active", "non-renewing", "attention")
#: Subscriptions Paystack will still charge (disabling one makes it non-renewing).
CHARGING = ("active", "attention")
#: When a subscription a payment created first charges again, after that payment: one billing
#: period. "Billing for subscriptions with a monthly interval depends on the day of the month
#: the subscription was created ... Subscriptions created on or between the 29th - 31st, will
#: get billed on the 28th of every subsequent month" (docs-v2.paystack.com/docs/payments/
#: subscriptions, read 26 Dec 2026): 28 to 31 days for a month, and a day either side for the
#: time of day it is charged (PR #228 review round 2, 4(a)). A year is not documented: 365 or
#: 366 days, or as few as 362 if the monthly 28th rule applies to it too, less a day for the
#: time of day read in Lagos (review round 3, F3: 361 to 367; the owner confirms annual dates
#: in test mode, ADR-032 owner action 7).
NEXT_PAYMENT = {
    "month": (timedelta(days=27), timedelta(days=32)),
    "year": (timedelta(days=361), timedelta(days=367)),
}
#: List Subscriptions: the documented page size, and how many pages a payer's list is read to.
PER_PAGE = 50
MAX_PAGES = 4


def _secret() -> str:
    return get_settings().billing_paystack_secret_key.get_secret_value()


def _data(payload: Mapping[str, Any]) -> Any:
    if payload.get("status") is not True:
        raise ProviderError("Paystack answered status false", retry=False)
    return payload.get("data")


async def _get(path: str, params: dict[str, str] | None = None) -> Any:
    return _data(await http.call("paystack", "GET", API + path, secret=_secret(), params=params))


async def _post(path: str, body: dict[str, Any]) -> Any:
    return _data(await http.call("paystack", "POST", API + path, secret=_secret(), body=body))


def _match(pattern: re.Pattern[str], value: object, what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise RefusedReadingError(f"Paystack answered an unexpected {what}")
    return value


def _time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RefusedReadingError("Paystack answered an unexpected date")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RefusedReadingError("Paystack answered an unexpected date") from None
    if parsed.tzinfo is None:
        raise RefusedReadingError("Paystack answered a date without a time zone")
    return parsed.astimezone(UTC)


def _test_mode(obj: Mapping[str, Any]) -> None:
    if obj.get("domain") != "test":
        raise RefusedReadingError("a live Paystack object (only test mode is allowed)")


def _price(plan: object) -> catalogue.Price:
    """The catalogue price a Paystack plan is, refused unless its amount, currency and interval
    are the catalogue's (a plan edited on the dashboard is not silently accepted)."""
    if not isinstance(plan, dict):
        raise RefusedReadingError("a Paystack subscription without a plan")
    code = plan.get("plan_code")
    found = catalogue.load(get_settings().billing_catalogue_json).by_ref(
        "paystack", code if isinstance(code, str) else ""
    )
    if found is None:
        raise RefusedReadingError("a Paystack plan that is not in the catalogue")
    if (
        plan.get("amount") != found.amount_minor
        or plan.get("currency") != "NGN"
        or _INTERVAL.get(str(plan.get("interval"))) != found.interval
    ):
        raise RefusedReadingError("a Paystack plan whose amount or interval is not the catalogue's")
    return found


def _authorization_code(obj: Mapping[str, Any]) -> str | None:
    """The card authorization a transaction was paid with, or a subscription charges."""
    found = obj.get("authorization")
    code = found.get("authorization_code") if isinstance(found, dict) else None
    return code if isinstance(code, str) and code else None


def _plan_code(tx: Mapping[str, Any]) -> str | None:
    """The plan a transaction subscribed the payer to: Verify Transaction's ``plan_object``, else
    its ``plan`` (the documented example, a payment with no plan, shows ``{}`` and ``null``)."""
    plan = tx.get("plan_object")
    code = plan.get("plan_code") if isinstance(plan, dict) else None
    if not code:
        code = tx.get("plan")
    return code if isinstance(code, str) and catalogue.PAYSTACK_PLAN.fullmatch(code) else None


def _due_since(sub: Mapping[str, Any]) -> datetime | None:
    """For a subscription in ``attention``: when its most recent invoice was raised (the charge
    that failed), as Paystack reports it."""
    if sub.get("status") != "attention":
        return None
    inv = sub.get("most_recent_invoice")
    if not isinstance(inv, dict):
        return None
    return _time(inv.get("created_at") or inv.get("period_start"))


def subscription_reading(sub: Mapping[str, Any], as_of: datetime) -> SubscriptionReading:
    _test_mode(sub)
    status, cancel = state.from_paystack(str(sub.get("status")))
    customer = sub.get("customer")
    created = sub.get("createdAt") or sub.get("created_at")
    return SubscriptionReading(
        subscription_ref=_match(_SUBSCRIPTION, sub.get("subscription_code"), "subscription"),
        customer_ref=_match(
            _CUSTOMER,
            customer.get("customer_code") if isinstance(customer, dict) else None,
            "customer",
        ),
        status=status,
        cancel_at_period_end=cancel,
        period_end=_time(sub.get("next_payment_date")),
        price=_price(sub.get("plan")),
        item_ref=_match(_TOKEN, sub.get("email_token"), "email token"),
        as_of=as_of,
        due_since=_due_since(sub),
        created_at=_time(created) if isinstance(created, str) else None,
    )


def _invoice_from_subscription(sub: Mapping[str, Any]) -> InvoiceReading | None:
    """The subscription's ``most_recent_invoice`` (paystack.com/docs/payments/subscriptions,
    "Handling subscription payment issues"), when it has one."""
    inv = sub.get("most_recent_invoice")
    if not isinstance(inv, dict):
        return None
    status = _INVOICE_STATUS.get(str(inv.get("status")))
    amount = inv.get("amount")
    issued = _time(inv.get("paid_at") or inv.get("period_start"))
    if status is None or not isinstance(amount, int) or issued is None:
        return None
    return InvoiceReading(
        ref=_match(_INVOICE, inv.get("invoice_code"), "invoice"),
        number=None,
        status=status,
        currency="NGN",
        amount_due_minor=amount,
        amount_paid_minor=amount if status == "paid" else 0,
        period_start=_time(inv.get("period_start")),
        period_end=_time(inv.get("period_end")),
        issued_at=issued,
        subscription_ref=_match(_SUBSCRIPTION, sub.get("subscription_code"), "subscription"),
        customer_ref=None,
    )


def transaction_reading(tx: Mapping[str, Any]) -> tuple[CheckoutReading | None, InvoiceReading]:
    """A verified transaction: the checkout it pays (when the reference is ours) and the payment
    as an invoice line."""
    _test_mode(tx)
    reference = _match(_ANY_REFERENCE, tx.get("reference"), "reference")
    if tx.get("currency") != "NGN":
        raise RefusedReadingError("a Paystack transaction in a currency other than naira")
    amount = tx.get("amount")
    if not isinstance(amount, int) or isinstance(amount, bool):
        raise RefusedReadingError("a Paystack transaction without an amount")
    status = _TRANSACTION_STATUS.get(str(tx.get("status")))
    if status is None:
        raise RefusedReadingError("a Paystack transaction with an unknown status")
    customer = tx.get("customer")
    code = customer.get("customer_code") if isinstance(customer, dict) else None
    customer_ref = _match(_CUSTOMER, code, "customer") if code else None
    paid_at = _time(tx.get("paid_at"))
    created = _time(tx.get("created_at")) or paid_at or datetime.now(UTC)
    invoice = InvoiceReading(
        ref=reference,
        number=None,
        status="paid" if status == "paid" else "failed" if status == "failed" else "open",
        currency="NGN",
        amount_due_minor=amount,
        amount_paid_minor=amount if status == "paid" else 0,
        period_start=None,
        period_end=None,
        issued_at=paid_at or created,
        subscription_ref=None,
        customer_ref=customer_ref,
    )
    ours = REFERENCE.fullmatch(reference)
    checkout = None
    if ours:
        checkout = CheckoutReading(
            checkout_id=ours.group(1),
            session_ref=reference,
            status=status,
            currency="NGN",
            amount_minor=amount,
            customer_ref=customer_ref,
            subscription_ref=None,
            price_ref=_plan_code(tx),
            paid_at=paid_at if status == "paid" else None,
        )
    return checkout, invoice


def _last_page(meta: object, page: int, shown: int) -> bool:
    """Whether List Subscriptions' ``page`` is its last: ``meta.pageCount`` says so (Subscription
    API, read 31 Dec 2026: ``meta {total, skipped, perPage, page, pageCount}``); with no usable
    ``meta``, only a page shorter than ``PER_PAGE`` is (a full one may have another after it)."""
    count = meta.get("pageCount") if isinstance(meta, dict) else None
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return page >= count
    return shown < PER_PAGE


def charges_a_period_after(interval: str, paid_at: datetime, next_payment: datetime) -> bool:
    """Whether a subscription that first charges again at ``next_payment`` is one billing
    period after a payment at ``paid_at`` (``NEXT_PAYMENT``): only such a one may be the
    subscription the payment made."""
    low, high = NEXT_PAYMENT[interval]
    return low <= next_payment - paid_at <= high


def reference_for(checkout_id: str) -> str:
    return f"co-{uuid.UUID(checkout_id)}"


class Paystack:
    """Every capability of the Paystack plug-in."""

    # --- Webhooks ---------------------------------------------------------------------------

    def verify(self, headers: Mapping[str, str], body: bytes, now: int) -> WebhookEvent:
        settings = get_settings()
        scheme = signatures.verify_paystack(
            headers.get("paystack-signature"),
            headers.get("x-paystack-signature"),
            body,
            signing_secret=settings.billing_paystack_webhook_secret.get_secret_value(),
            secret_key=settings.billing_paystack_secret_key.get_secret_value(),
            now=now,
        )
        try:
            event = json.loads(body)
        except ValueError:
            raise signatures.SignatureError("the body is not JSON") from None
        if not isinstance(event, dict):
            raise signatures.SignatureError("the body is not a Paystack event")
        event_type = event.get("event")
        data = event.get("data")
        if not isinstance(event_type, str) or not re.fullmatch(r"[a-z_.]{1,100}", event_type):
            raise signatures.SignatureError("the event has no type")
        # Which header accepted it, by name only: the check before an optional signing secret
        # is relied on (ADR-032 owner action 3, RB-26; PR #228 review round 7).
        log.info("billing: paystack webhook accepted (%s, %s)", event_type, scheme)
        object_ref = ""
        if isinstance(data, dict):
            if event_type == "charge.success":
                value = data.get("reference")
                object_ref = value if isinstance(value, str) else ""
                pattern = _ANY_REFERENCE
            else:
                sub = data.get("subscription") if event_type.startswith("invoice.") else data
                value = sub.get("subscription_code") if isinstance(sub, dict) else None
                object_ref = value if isinstance(value, str) else ""
                pattern = _SUBSCRIPTION
            if object_ref and not pattern.fullmatch(object_ref):
                object_ref = ""
        dedup = "sha256:" + hashlib.sha256(body).hexdigest()
        return WebhookEvent("paystack", dedup, event_type, object_ref)

    async def read(self, event: WebhookEvent) -> Reading:
        if not event.object_ref:
            return Reading()
        if event.event_type == "charge.success":
            return await self._read_transaction(event.object_ref)
        if event.event_type.startswith(("subscription.", "invoice.")):
            sub = await self._raw_subscription(event.object_ref)
            return Reading(
                subscription=subscription_reading(sub, datetime.now(UTC)),
                invoice=_invoice_from_subscription(sub),
            )
        return Reading()

    async def _read_transaction(self, reference: str) -> Reading:
        if not REFERENCE.fullmatch(reference):
            # Not one of our checkouts (a renewal's charge): its subscription and invoice come
            # with the subscription's own events, and it names no workspace.
            return Reading()
        tx = await _get(f"/transaction/verify/{quote(reference, safe='')}")
        if not isinstance(tx, dict):
            raise RefusedReadingError("Paystack answered no transaction")
        checkout, invoice = transaction_reading(tx)
        if checkout is None or checkout.session_ref != reference:
            raise RefusedReadingError("Paystack answered another transaction")
        candidates: tuple[SubscriptionReading, ...] = ()
        if checkout.status == "paid":
            candidates = await self._candidates(tx)
        return Reading(invoice=invoice, checkout=checkout, candidates=candidates)

    async def _subscriptions_of(self, customer: object) -> list[dict[str, Any]]:
        """Every subscription of the customer (List Subscriptions, ``customer`` is the
        customer's integer id), read page by page up to ``MAX_PAGES``. The last page is the
        one ``meta.pageCount`` names (a short page when Paystack sends no ``meta``). A list
        that runs past the pages read is unknown, never "none": ``ProviderError`` (retried),
        as is an answer that is not a list (PR #228 review round 6, R6-b)."""
        customer_id = customer.get("id") if isinstance(customer, dict) else None
        if not isinstance(customer_id, int) or isinstance(customer_id, bool):
            raise RefusedReadingError("Paystack answered a customer without an id")
        found: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            params = {"customer": str(customer_id), "perPage": str(PER_PAGE), "page": str(page)}
            answer = await http.call(
                "paystack", "GET", API + "/subscription", secret=_secret(), params=params
            )
            subs = _data(answer)
            if not isinstance(subs, list):
                raise ProviderError("Paystack answered no list of subscriptions")
            found.extend(s for s in subs if isinstance(s, dict))
            if _last_page(answer.get("meta"), page, len(subs)):
                return found
        raise ProviderError(f"the payer's subscriptions run past {MAX_PAGES} pages")

    async def _candidates(self, tx: Mapping[str, Any]) -> tuple[SubscriptionReading, ...]:
        """The payer's live subscriptions this payment may have created, oldest first: created
        at or after it, charging the card it was paid with, and next charging about one billing
        period after it (a subscription made with a start date, as a plan change makes, is not
        one; review round 2, 4(a)). Only ones on catalogue plans are named (another plan of the
        payer's is never ours). A ``non-renewing`` one is named with its end
        (``cancel_at_period_end``): the service never binds it to a payment (review round 6,
        R6-c), but a deleted workspace's late payment still names its own, already ended,
        rather than another workspace's purchase after it."""
        paid_at = _time(tx.get("paid_at"))
        if paid_at is None:
            return ()
        card = _authorization_code(tx)
        now = datetime.now(UTC)
        named = []
        for sub in await self._subscriptions_of(tx.get("customer")):
            if sub.get("status") not in LIVE_SUBSCRIPTION:
                continue
            if card is not None and _authorization_code(sub) != card:
                continue  # another card: another payment's subscription
            try:
                reading = subscription_reading(sub, now)
            except RefusedReadingError:
                continue  # not a catalogue plan, or live mode: never one of ours
            if reading.created_at is None or reading.created_at < paid_at:
                continue
            if reading.period_end is not None and charges_a_period_after(
                reading.price.interval, paid_at, reading.period_end
            ):
                named.append(reading)
        named.sort(key=lambda r: (r.created_at, r.subscription_ref))
        return tuple(named)

    async def _raw_subscription(self, code: str) -> dict[str, Any]:
        sub = await _get(f"/subscription/{_match(_SUBSCRIPTION, code, 'subscription')}")
        if not isinstance(sub, dict):
            raise RefusedReadingError("Paystack answered no subscription")
        return sub

    # --- Checkout ---------------------------------------------------------------------------

    async def start(self, request: CheckoutRequest) -> CheckoutStarted:
        if not request.email:
            raise ProviderError("Paystack needs the payer's email", retry=False)
        reference = reference_for(request.checkout_id)
        data = await _post(
            "/transaction/initialize",
            {
                "email": request.email,
                "amount": str(request.price.amount_minor),
                "currency": "NGN",
                "reference": reference,
                "callback_url": request.success_url,
                "plan": request.price.provider_ref,
                "metadata": json.dumps(
                    {"checkout": request.checkout_id, "workspace": request.tenant_id}
                ),
            },
        )
        if not isinstance(data, dict) or data.get("reference") != reference:
            raise RefusedReadingError("Paystack answered another transaction")
        url = data.get("authorization_url")
        if not isinstance(url, str) or not _hosted(url, CHECKOUT_HOSTS):
            raise RefusedReadingError("Paystack answered a checkout page that is not Paystack's")
        return CheckoutStarted(session_ref=reference, url=url)

    async def read_checkout(self, session_ref: str, checkout_id: str) -> Reading:
        if session_ref != reference_for(checkout_id):
            raise RefusedReadingError("not this checkout's reference")
        return await self._read_transaction(session_ref)

    async def expire(self, session_ref: str, *, attempt: int) -> CheckoutStatus:
        """Paystack's Transaction API has no call that expires or cancels an initialized
        transaction (docs-v2, read 1 Jan 2027), so nothing is sent and nothing is retried
        (``retry=False``). No path queues it: only a Stripe checkout's expiry is queued."""
        raise ProviderError("a Paystack transaction cannot be expired", retry=False)

    # --- Subscriptions ----------------------------------------------------------------------

    async def fetch(self, subscription_ref: str) -> SubscriptionReading:
        return subscription_reading(await self._raw_subscription(subscription_ref), _now())

    async def preview(
        self, current: SubscriptionReading, price: catalogue.Price, *, upgrade: bool
    ) -> PlanPreview:
        """Nothing is charged now: the new plan starts on the next payment date."""
        return PlanPreview(amount_minor=0, currency="NGN")

    async def change(
        self,
        current: SubscriptionReading,
        price: catalogue.Price,
        *,
        upgrade: bool,
        key: str,
        proration_date: int | None = None,
        since: datetime | None = None,
        final: bool = False,
        starts_at: datetime | None = None,
        exclude: Collection[str] = (),
    ) -> PlanChange:
        """Disable the current subscription, then create the new one from its next payment
        date (``starts_at``: the date the change kept at its first attempt, so a retry never
        reads it from a subscription already disabled, PR #228 review round 2, R2). Safe to
        run again: a subscription this change already made is reused (``reused``), never one
        in ``exclude`` (the caller's: another workspace holds it, or a payment may still bind
        it, review round 4, P6). When
        creating fails for certain (a 4xx), or on the ``final`` attempt, the old one is enabled
        again (``ProviderError.undone`` says whether that worked); when the outcome is unknown
        (no answer, a 5xx) the old one stays disabled and the caller tries again, so the two
        are never both charging."""
        sub = await self._raw_subscription(current.subscription_ref)
        reading = subscription_reading(sub, _now())
        starts = starts_at or reading.period_end
        authorization = sub.get("authorization")
        auth_code = (
            authorization.get("authorization_code") if isinstance(authorization, dict) else None
        )
        if starts is None or not isinstance(auth_code, str):
            raise ProviderError("the Paystack subscription cannot be moved", retry=False)
        toggle = {"code": current.subscription_ref, "token": reading.item_ref}
        if sub.get("status") in CHARGING:
            # Disabled first (D6): the customer is never charged twice.
            await _post("/subscription/disable", toggle)
        made = await self._made_for(sub, price, starts, since, exclude)
        if made is not None:
            return PlanChange(reading=None, scheduled_ref=made, starts_at=starts, reused=True)
        try:
            created = await _post(
                "/subscription",
                {
                    "customer": reading.customer_ref,
                    "plan": price.provider_ref,
                    "authorization": auth_code,
                    "start_date": starts.isoformat().replace("+00:00", "Z"),
                },
            )
        except ProviderError as exc:
            # Created after all (the answer was lost)? Then it is the change.
            made = await self._made_for(sub, price, starts, since, exclude)
            if made is not None:
                return PlanChange(reading=None, scheduled_ref=made, starts_at=starts, reused=True)
            if exc.retry and not final:
                raise  # unknown: tried again later, the old one still disabled
            # The old one was disabled for this change: enable it again.
            try:
                await _post("/subscription/enable", toggle)
                undone = True
            except ProviderError:
                undone = False
            raise ProviderError(
                str(exc),
                status=exc.status,
                retry=exc.retry,
                code=exc.code,
                param=exc.param,
                undone=undone,
            ) from None
        if not isinstance(created, dict):
            raise RefusedReadingError("Paystack answered no subscription")
        code = _match(_SUBSCRIPTION, created.get("subscription_code"), "subscription")
        return PlanChange(reading=None, scheduled_ref=code, starts_at=starts)

    async def _made_for(
        self,
        sub: Mapping[str, Any],
        price: catalogue.Price,
        starts: datetime,
        since: datetime | None,
        exclude: Collection[str] = (),
    ) -> str | None:
        """A subscription this change already created (``_made``), the oldest, not one in
        ``exclude``."""
        made = await self._made(sub.get("customer"), price, starts, since)
        made = [
            m
            for m in made
            if m.get("subscription_code") != sub.get("subscription_code")
            and m.get("subscription_code") not in exclude
        ]
        return (
            _match(_SUBSCRIPTION, made[0].get("subscription_code"), "subscription")
            if made
            else None
        )

    async def _made(
        self,
        customer: object,
        price: catalogue.Price,
        starts: datetime,
        since: datetime | None,
    ) -> list[dict[str, Any]]:
        """The subscriptions a change made, oldest first: the customer's, on the new plan,
        still charging, starting within a minute of the change's date and created since the
        change began (to the second: Paystack's times have no fraction)."""
        if since is None:
            return []
        floor = since.astimezone(UTC).replace(microsecond=0)
        found: list[tuple[datetime, str, dict[str, Any]]] = []
        for other in await self._subscriptions_of(customer):
            plan = other.get("plan")
            code = other.get("subscription_code")
            if (
                not isinstance(code, str)
                or not isinstance(plan, dict)
                or plan.get("plan_code") != price.provider_ref
                or other.get("status") not in CHARGING
            ):
                continue
            try:
                start = _time(other.get("next_payment_date"))
                created = _time(other.get("createdAt") or other.get("created_at"))
            except RefusedReadingError:
                continue
            if (
                start is not None
                and created is not None
                and abs(start - starts) < timedelta(minutes=1)
                and created >= floor
            ):
                found.append((created, code, other))
        found.sort(key=lambda f: (f[0], f[1]))
        return [other for _, _, other in found]

    async def made_by_change(
        self,
        customer_ref: str,
        price: catalogue.Price,
        starts: datetime,
        since: datetime,
    ) -> list[SubscriptionReading]:
        """Every subscription a plan change of this customer made (``_made``), as Paystack
        holds it now: the customer is read by its code (Fetch Customer) for the integer id
        List Subscriptions takes. Raises ``ProviderError`` when Paystack does not answer, or
        when the customer's list runs past the pages read, so "none found" always means none
        made (PR #228 review round 3, F1 and F2; round 6, R6-b)."""
        code = _match(_CUSTOMER, customer_ref, "customer")
        customer = await _get(f"/customer/{quote(code, safe='')}")
        if not isinstance(customer, dict) or customer.get("customer_code") != code:
            raise RefusedReadingError("Paystack answered another customer")
        now = _now()
        found = []
        for other in await self._made(customer, price, starts, since):
            try:
                found.append(subscription_reading(other, now))
            except RefusedReadingError:
                continue  # live mode or not a catalogue plan: never one of ours
        return found

    async def end(self, subscription_ref: str) -> Ended:
        sub = await self._raw_subscription(subscription_ref)
        if sub.get("status") not in CHARGING:
            return "already_ended"
        token = _match(_TOKEN, sub.get("email_token"), "email token")
        await _post("/subscription/disable", {"code": subscription_ref, "token": token})
        return "ended"

    async def cancel(self, current: SubscriptionReading, *, key: str) -> SubscriptionReading:
        await _post(
            "/subscription/disable", {"code": current.subscription_ref, "token": current.item_ref}
        )
        return await self.fetch(current.subscription_ref)

    async def resume(self, current: SubscriptionReading, *, key: str) -> SubscriptionReading:
        await _post(
            "/subscription/enable", {"code": current.subscription_ref, "token": current.item_ref}
        )
        return await self.fetch(current.subscription_ref)


def _now() -> datetime:
    return datetime.now(UTC)


def _hosted(url: str, hosts: frozenset[str]) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname in hosts and parts.port is None


class _CheckoutCapability:
    def __init__(self, impl: Paystack) -> None:
        self._impl = impl

    async def start(self, request: CheckoutRequest) -> CheckoutStarted:
        return await self._impl.start(request)

    async def read(self, session_ref: str, checkout_id: str) -> Reading:
        return await self._impl.read_checkout(session_ref, checkout_id)

    async def expire(self, session_ref: str, *, attempt: int) -> CheckoutStatus:
        return await self._impl.expire(session_ref, attempt=attempt)


def build() -> PaymentProvider:
    impl = Paystack()
    return PaymentProvider(
        name="paystack",
        currencies=("NGN",),
        intervals=("month", "year"),
        webhooks=impl,
        checkout=_CheckoutCapability(impl),
        subscriptions=impl,
        checkout_hosts=CHECKOUT_HOSTS,
    )
