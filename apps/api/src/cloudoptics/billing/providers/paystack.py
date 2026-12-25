"""Paystack (naira), in test mode only (ADR-032; docs read 25 Dec 2026).

- Checkout: Initialize Transaction with the catalogue plan code (``plan`` "will override the
  amount", paystack.com/docs/api/transaction) and our own reference, then Paystack's hosted
  page (PCI DSS SAQ A: card details never reach us). Paying it subscribes the customer to the
  plan. Amounts are in kobo (the naira's subunit, x100).
- Webhooks: ``Paystack-Signature`` (or, with no signing secret configured, the legacy
  ``x-paystack-signature``) checked on the raw body (``signatures.verify_paystack``). The body
  only names the object to read: a transaction is checked with Verify Transaction ("verify the
  status and amount of the transaction before you give value"), a subscription is fetched.
- Plan changes: Paystack has no in-place change; "pass a start_date parameter ... when you
  want to switch a customer to a different plan" (paystack.com/docs/payments/subscriptions).
  The current subscription is disabled first (so the customer can never be charged twice) and
  a new one on the new plan starts on its next payment date: a change applies at the next
  cycle, with no proration (founder decision D6).
- Paystack has no idempotency keys; a transaction reference is unique, so starting the same
  checkout twice cannot charge twice.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

from cloudoptics.billing import catalogue, signatures, state
from cloudoptics.billing.providers import http
from cloudoptics.billing.providers.base import (
    CheckoutReading,
    CheckoutRequest,
    CheckoutStarted,
    CheckoutStatus,
    InvoiceReading,
    InvoiceStatus,
    PaymentProvider,
    PlanChange,
    ProviderError,
    Reading,
    RefusedReadingError,
    SubscriptionReading,
    WebhookEvent,
)
from cloudoptics.platform.settings import get_settings

API = "https://api.paystack.co"
#: paystack.com/docs/payments/webhooks, "IP whitelisting", read 25 Dec 2026 (test and live).
WEBHOOK_IPS = frozenset({"52.31.139.75", "52.49.173.169", "52.214.14.220"})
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
LIVE_SUBSCRIPTION = ("active", "non-renewing", "attention")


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


def subscription_reading(sub: Mapping[str, Any], as_of: datetime) -> SubscriptionReading:
    _test_mode(sub)
    status, cancel = state.from_paystack(str(sub.get("status")))
    customer = sub.get("customer")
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
        )
    return checkout, invoice


def reference_for(checkout_id: str) -> str:
    return f"co-{uuid.UUID(checkout_id)}"


class Paystack:
    """Every capability of the Paystack plug-in."""

    # --- Webhooks ---------------------------------------------------------------------------

    def verify(self, headers: Mapping[str, str], body: bytes, now: int) -> WebhookEvent:
        settings = get_settings()
        signatures.verify_paystack(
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
        tx = await _get(f"/transaction/verify/{quote(reference, safe='')}")
        if not isinstance(tx, dict):
            raise RefusedReadingError("Paystack answered no transaction")
        checkout, invoice = transaction_reading(tx)
        if checkout is not None and checkout.session_ref != reference:
            raise RefusedReadingError("Paystack answered another transaction")
        sub = None
        if checkout is not None and checkout.status == "paid":
            sub = await self._subscription_of(tx)
        return Reading(subscription=sub, invoice=invoice, checkout=checkout)

    async def _subscription_of(self, tx: Mapping[str, Any]) -> SubscriptionReading | None:
        """The subscription paying the plan created (Paystack creates it after the charge; it
        may not exist yet, and the ``subscription.create`` event brings it then)."""
        customer = tx.get("customer")
        customer_id = customer.get("id") if isinstance(customer, dict) else None
        if not isinstance(customer_id, int) or isinstance(customer_id, bool):
            return None
        subs = await _get("/subscription", params={"customer": str(customer_id)})
        if not isinstance(subs, list):
            return None
        live = [s for s in subs if isinstance(s, dict) and s.get("status") in LIVE_SUBSCRIPTION]
        if not live:
            return None
        newest = max(live, key=lambda s: str(s.get("createdAt", "")))
        return subscription_reading(newest, datetime.now(UTC))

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

    # --- Subscriptions ----------------------------------------------------------------------

    async def fetch(self, subscription_ref: str) -> SubscriptionReading:
        return subscription_reading(await self._raw_subscription(subscription_ref), _now())

    async def change(
        self, current: SubscriptionReading, price: catalogue.Price, *, upgrade: bool, key: str
    ) -> PlanChange:
        sub = await self._raw_subscription(current.subscription_ref)
        reading = subscription_reading(sub, _now())
        starts = reading.period_end
        authorization = sub.get("authorization")
        auth_code = (
            authorization.get("authorization_code") if isinstance(authorization, dict) else None
        )
        if starts is None or not isinstance(auth_code, str):
            raise ProviderError("the Paystack subscription cannot be moved", retry=False)
        if sub.get("status") in ("active", "attention"):
            # Disabled first: if creating the new one then fails, the customer keeps the paid
            # period and is never charged twice.
            await _post(
                "/subscription/disable",
                {"code": current.subscription_ref, "token": reading.item_ref},
            )
        created = await _post(
            "/subscription",
            {
                "customer": reading.customer_ref,
                "plan": price.provider_ref,
                "authorization": auth_code,
                "start_date": starts.isoformat().replace("+00:00", "Z"),
            },
        )
        if not isinstance(created, dict):
            raise RefusedReadingError("Paystack answered no subscription")
        code = _match(_SUBSCRIPTION, created.get("subscription_code"), "subscription")
        return PlanChange(reading=None, scheduled_ref=code, starts_at=starts)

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


def build() -> PaymentProvider:
    impl = Paystack()
    return PaymentProvider(
        name="paystack",
        currencies=("NGN",),
        intervals=("month", "year"),
        webhooks=impl,
        checkout=_CheckoutCapability(impl),
        subscriptions=impl,
        webhook_ips=WEBHOOK_IPS,
        checkout_hosts=CHECKOUT_HOSTS,
    )
