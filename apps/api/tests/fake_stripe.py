"""A fake Stripe API in test mode (an ``httpx`` transport) for the billing tests.

Install it with ``billing.providers.http.set_transport(fake.transport())``; nothing reaches
Stripe. Every object copies the shape documented at docs.stripe.com/api (read 25 Dec 2026):
the Checkout Session, Subscription (period fields on the item), Price, Invoice (the
subscription under ``parent.subscription_details``) and Event objects. Only the documented
endpoints the plug-in calls exist:

- ``POST /v1/checkout/sessions`` (form encoded; ``subscription_data[billing_mode][type]``
  becomes the subscription's ``billing_mode``), ``GET /v1/checkout/sessions/{id}``,
  ``POST /v1/checkout/sessions/{id}/expire`` (only an ``open`` session; otherwise an error);
- ``GET /v1/subscriptions/{id}``, ``POST /v1/subscriptions/{id}`` (``items[0][id|price]``,
  ``proration_behavior``, ``proration_date``, ``payment_behavior``,
  ``cancel_at_period_end``), ``DELETE /v1/subscriptions/{id}`` (canceled now);
- ``POST /v1/invoices/create_preview`` (``subscription_details[...]``: the proration lines,
  with ``parent.subscription_item_details.proration`` true, and the next period's line);
- ``GET /v1/invoices/{id}``, ``GET /v1/events/{id}``.

Idempotency as documented (docs.stripe.com/api/idempotent_requests, read again 1 Jan 2027):
every POST needs a key (stricter than Stripe, which only recommends one, so a call without one
fails here); the first response for a key is saved and replayed, a ``500`` included ("Retries
with the same key return the saved response, including ``500`` errors"; Advanced error
handling, docs.stripe.com/error-low-level, read 1 Jan 2027: "Stripe caches ``500`` responses
from ``POST`` requests that use an idempotency key"), and the same key on another endpoint or
with other parameters is an ``idempotency_error`` ("compares incoming parameters to those of
the original request and errors if they're not the same"); a request refused before it runs
(invalid parameters) saves nothing; DELETE takes no key. A Checkout Session's ``expires_at``
must be 30 minutes to 24 hours after the session is created, which is when its request
arrives (``arrival()``) (Create a Checkout Session: "It can be anywhere from 30 minutes to 24
hours after Checkout Session creation"); any other is refused as an ``invalid_request_error``
on ``expires_at``.
Prorations are to the second: ``prorated(amount, item, at)`` is an amount's share of the item's
period left at ``at``.

``pay(session_id)`` stands in for the customer paying on the hosted page: it completes the
session, creates the customer, the subscription and its paid invoice, and returns the events
Stripe would send, which ``signed`` turns into a webhook (body and ``Stripe-Signature``).
Errors are ``{"error": {"type": ..., "code": ..., "message": ...}}`` as documented.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from typing import Any, Self
from urllib.parse import parse_qs

import httpx
import pytest

from cloudoptics.billing import catalogue
from cloudoptics.billing.providers import base as provider_base
from cloudoptics.billing.providers import stripe as stripe_plugin

SECRET_KEY = "sk_test_" + "f" * 24
WEBHOOK_SECRET = "whsec_" + "e" * 32
PERIOD = 30 * 24 * 3600


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


def our_clock(monkeypatch: pytest.MonkeyPatch, *times: datetime | None) -> list[datetime | None]:
    """Set the clock of our Stripe plug-in (ours, not Stripe's: that is ``FakeStripe.now``).
    Each ``datetime.now`` it reads answers the next of ``times`` and then keeps answering the
    last; ``None`` is the real time. Returns the queue, which a test may append to."""
    queue: list[datetime | None] = list(times) or [None]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            at = queue.pop(0) if len(queue) > 1 else queue[0]
            real = datetime.now(UTC) if at is None else at
            return cls.fromtimestamp(real.timestamp(), tz)

    monkeypatch.setattr(stripe_plugin, "datetime", Clock)
    return queue


def our_monotonic(monkeypatch: pytest.MonkeyPatch, *offsets: float) -> list[float]:
    """Move the monotonic clock a checkout's age is kept on (``RecordAge``: read when the route
    reads the record's age, and again when Stripe's plug-in decides whether it can send): each
    read answers the real ``time.monotonic()`` plus the next of ``offsets`` (seconds) and then
    keeps answering the last. Returns the queue, which a test may change. Only that clock
    moves; asyncio's own is untouched."""
    queue = list(offsets) or [0.0]

    def monotonic() -> float:
        offset = queue.pop(0) if len(queue) > 1 else queue[0]
        return time.monotonic() + offset

    monkeypatch.setattr(provider_base, "monotonic", monotonic)
    return queue


def prorated(amount: int, item: dict[str, Any], at: int) -> int:
    """``amount``'s share of the item's current period left at ``at`` (to the second)."""
    start, end = item["current_period_start"], item["current_period_end"]
    return round(amount * (end - at) / (end - start))


def price_object(price: catalogue.Price) -> dict[str, Any]:
    return {
        "id": price.provider_ref,
        "object": "price",
        "active": True,
        "billing_scheme": "per_unit",
        "created": 1679609766,
        "currency": price.currency.lower(),
        "custom_unit_amount": None,
        "livemode": False,
        "lookup_key": None,
        "metadata": {},
        "nickname": None,
        "product": "prod_Na6dGcTsmU0I4R",
        "recurring": {
            "interval": price.interval,
            "interval_count": 1,
            "trial_period_days": None,
            "usage_type": "licensed",
        },
        "tax_behavior": "unspecified",
        "tiers_mode": None,
        "transform_quantity": None,
        "type": "recurring",
        "unit_amount": price.amount_minor,
        "unit_amount_decimal": str(price.amount_minor),
    }


@dataclass
class FakeStripe:
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    subscriptions: dict[str, dict[str, Any]] = field(default_factory=dict)
    invoices: dict[str, dict[str, Any]] = field(default_factory=dict)
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    prices: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Saved answers by idempotency key: the first request's path and form, and its status and
    #: body (a 200, or a 500: "Stripe caches ``500`` responses from ``POST`` requests that use
    #: an idempotency key", Advanced error handling, read 1 Jan 2027).
    idempotency: dict[str, tuple[str, dict[str, str], int, dict[str, Any]]] = field(
        default_factory=dict
    )
    requests: list[httpx.Request] = field(default_factory=list)
    #: Answer every call with this status (outage tests). A 500 to a POST with a key is saved
    #: under the key and replayed, as Stripe does; any other status is not saved.
    fail_with: int | None = None
    #: ``fail_once[path]``: the next N POSTs to ``path`` under a new key are answered 500 and
    #: do nothing; ``lose_answer[path]``: the next N are done but answered 500 (Stripe: "Treat
    #: the outcome of a request that returns ``500`` as indeterminate: the operation might have
    #: produced side effects", Advanced error handling, read 1 Jan 2027). Either 500 is saved
    #: under its key and replayed to every retry with that key, as Stripe does.
    fail_once: dict[str, int] = field(default_factory=dict)
    lose_answer: dict[str, int] = field(default_factory=dict)
    #: ``refuse[path]``: every POST to ``path`` is answered this status and does nothing, the
    #: answer not saved (403: "The API key doesn't have permissions to perform the request",
    #: Errors; "Errors that occur before execution begins ... don't cache a result", Advanced
    #: error handling; both read 1 Jan 2027).
    refuse: dict[str, int] = field(default_factory=dict)
    #: Run once each, just after the next POST has been answered: a change someone else
    #: makes at Stripe (the Dashboard) between our call and our next read.
    after_post: list[Callable[[], None]] = field(default_factory=list)
    #: When ``now`` was last set (the real ``time.monotonic()``): set with it, below.
    _now_set_at: float = field(default=0.0, init=False, repr=False, compare=False)
    #: Stripe's clock as a test sets it (Unix seconds): when the fake was made, or the time a
    #: test gave (``fake.now = t``). The objects' timestamps read it as it is; a request's own
    #: time (``arrival``) is it run on by the real time since it was set.
    now: int = field(default_factory=lambda: int(time.time()))

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name == "now":
            super().__setattr__("_now_set_at", time.monotonic())

    def __post_init__(self) -> None:
        for price in catalogue.load().prices:
            if price.provider == "stripe":
                self.prices[price.provider_ref] = price_object(price)

    def arrival(self) -> int:
        """The time at Stripe as this request arrives: ``now`` run on by the real time since it
        was set, so a long test is measured as Stripe would measure it (review N2)."""
        return self.now + int(time.monotonic() - self._now_set_at)

    # --- Transport --------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != "api.stripe.com":
            return httpx.Response(404)
        if request.headers.get("authorization") != f"Bearer {SECRET_KEY}":
            return self._error(401, "invalid_request_error", None, "Invalid API Key provided")
        path = request.url.path
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        key = request.headers.get("idempotency-key") if request.method == "POST" else None
        if self.fail_with is not None:
            failed = self._error(self.fail_with, "api_error", None, "Something went wrong")
            if self.fail_with == 500 and key and key not in self.idempotency:
                self.idempotency[key] = (path, form, 500, failed.json())
            return failed
        if request.method == "POST":
            if not key:
                return self._error(400, "invalid_request_error", "missing_key", "no key")
            if len(key) > 255:  # "Idempotency keys are up to 255 characters long"
                return self._error(400, "invalid_request_error", None, "key too long")
            if path in self.refuse:
                return self._error(self.refuse[path], "invalid_request_error", None, "refused")
            if key in self.idempotency:
                first_path, first_form, status, saved = self.idempotency[key]
                if (first_path, first_form) != (path, form):
                    return self._error(
                        400,
                        "idempotency_error",
                        None,
                        "Keys for idempotent requests can only be used with the same "
                        "parameters they were first used with.",
                    )
                return httpx.Response(status, json=saved)
            if self.fail_once.get(path):
                self.fail_once[path] -= 1
                return self._saved_500(key, path, form)
            answer = self._post(path, form)
            if self.lose_answer.get(path):
                self.lose_answer[path] -= 1
                return self._saved_500(key, path, form)
            if answer.status_code == 200:
                self.idempotency[key] = (path, form, 200, answer.json())
            while self.after_post:
                self.after_post.pop(0)()
            return answer
        if request.method == "DELETE":
            if path.startswith("/v1/subscriptions/"):
                return self._cancel_now(path.rsplit("/", 1)[-1])
            return self._error(404, "invalid_request_error", "resource_missing", "Unrecognized")
        parts = path.strip("/").split("/")
        stores = {
            ("v1", "checkout", "sessions"): self.sessions,
            ("v1", "subscriptions"): self.subscriptions,
            ("v1", "invoices"): self.invoices,
            ("v1", "events"): self.events,
        }
        store = stores.get(tuple(parts[:-1]))
        if store is None or parts[-1] not in store:
            return self._error(404, "invalid_request_error", "resource_missing", "No such object")
        return httpx.Response(200, json=store[parts[-1]])

    def _saved_500(self, key: str, path: str, form: dict[str, str]) -> httpx.Response:
        """A 500 saved under ``key``: a retry with the key gets it again, not a new run."""
        failed = self._error(500, "api_error", None, "Something went wrong")
        self.idempotency[key] = (path, form, 500, failed.json())
        return failed

    def _error(
        self, status: int, kind: str, code: str | None, message: str, param: str | None = None
    ) -> httpx.Response:
        error = {"type": kind, "code": code, "message": message}
        if param is not None:
            error["param"] = param
        return httpx.Response(status, json={"error": error})

    def _post(self, path: str, form: dict[str, str]) -> httpx.Response:
        if path == "/v1/checkout/sessions":
            return self._create_session(form)
        if path.startswith("/v1/checkout/sessions/") and path.endswith("/expire"):
            return self._expire_session(path.split("/")[-2])
        if path.startswith("/v1/subscriptions/"):
            return self._update_subscription(path.rsplit("/", 1)[-1], form)
        if path == "/v1/invoices/create_preview":
            return self._preview(form)
        return self._error(404, "invalid_request_error", "resource_missing", "Unrecognized URL")

    def _expire_session(self, sid: str) -> httpx.Response:
        session = self.sessions.get(sid)
        if session is None:
            return self._error(404, "invalid_request_error", "resource_missing", "No such")
        if session["status"] != "open":
            return self._error(
                400,
                "invalid_request_error",
                "checkout_session_not_expirable",
                "This Checkout Session is not in an expireable state.",
            )
        session.update(status="expired", url=None)
        return httpx.Response(200, json=self._public(session))

    # --- Checkout Sessions ------------------------------------------------------------------

    def _create_session(self, form: dict[str, str]) -> httpx.Response:
        price = self.prices.get(form.get("line_items[0][price]", ""))
        if form.get("mode") != "subscription" or price is None:
            return self._error(400, "invalid_request_error", "resource_missing", "No such price")
        sid = "cs_test_" + secrets.token_hex(24)
        metadata = {k[9:-1]: v for k, v in form.items() if k.startswith("metadata[")}
        sub_metadata = {
            k[len("subscription_data[metadata][") : -1]: v
            for k, v in form.items()
            if k.startswith("subscription_data[metadata][")
        }
        mode = form.get("subscription_data[billing_mode][type]", "flexible")
        if mode not in ("classic", "flexible"):
            return self._error(400, "invalid_request_error", "parameter_invalid_empty", "mode")
        created = self.arrival()
        expires_at = int(form.get("expires_at", created + 24 * 3600))
        if not created + 30 * 60 <= expires_at <= created + 24 * 3600:
            return self._error(
                400,
                "invalid_request_error",
                None,
                "expires_at must be 30 minutes to 24 hours after the session is created",
                param="expires_at",
            )
        session = {
            "id": sid,
            "object": "checkout.session",
            "after_expiration": None,
            "allow_promotion_codes": None,
            "amount_subtotal": price["unit_amount"],
            "amount_total": price["unit_amount"],
            "automatic_tax": {"enabled": False, "liability": None, "status": None},
            "billing_address_collection": None,
            "cancel_url": form.get("cancel_url"),
            "client_reference_id": form.get("client_reference_id"),
            "collected_information": None,
            "consent": None,
            "consent_collection": None,
            "created": created,
            "currency": price["currency"],
            "custom_fields": [],
            "custom_text": {"shipping_address": None, "submit": None},
            "customer": form.get("customer"),
            "customer_creation": "if_required",
            "customer_details": None,
            "customer_email": None,
            "expires_at": expires_at,
            "invoice": None,
            "livemode": False,
            "locale": None,
            "metadata": metadata,
            "mode": "subscription",
            "payment_intent": None,
            "payment_link": None,
            "payment_method_collection": "always",
            "payment_method_options": {},
            "payment_method_types": ["card"],
            "payment_status": "unpaid",
            "phone_number_collection": {"enabled": False},
            "recovered_from": None,
            "setup_intent": None,
            "shipping_address_collection": None,
            "shipping_cost": None,
            "shipping_options": [],
            "status": "open",
            "submit_type": None,
            "subscription": None,
            "success_url": form.get("success_url"),
            "total_details": {"amount_discount": 0, "amount_shipping": 0, "amount_tax": 0},
            "return_url": None,
            "ui_mode": "hosted_page",
            "url": f"https://checkout.stripe.com/c/pay/{sid}#fidkdWxOYHwnPyd1blpxYHZxWjA0",
            "_subscription_metadata": sub_metadata,
            "_billing_mode": mode,
            "_price": price["id"],
        }
        self.sessions[sid] = session
        return httpx.Response(200, json=self._public(session))

    @staticmethod
    def _public(obj: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in obj.items() if not k.startswith("_")}

    def pay(self, session_id: str, *, status: str = "active") -> list[dict[str, Any]]:
        """The customer pays on the hosted page: the session completes, and the customer,
        subscription and paid invoice exist. Returns the events, in the order generated."""
        session = self.sessions[session_id]
        price = self.prices[session["_price"]]
        customer = session["customer"] or _id("cus")
        sub = self.subscription(customer, price, status=status)
        sub["metadata"] = dict(session["_subscription_metadata"])
        sub["billing_mode"] = {
            "type": session["_billing_mode"],
            "flexible": {"proration_discounts": "included"}
            if session["_billing_mode"] == "flexible"
            else None,
            "updated_at": self.now,
        }
        invoice = self.invoice(sub, paid=status == "active")
        session.update(
            status="complete",
            payment_status="paid" if status == "active" else "unpaid",
            customer=customer,
            subscription=sub["id"],
            invoice=invoice["id"],
        )
        return [
            self.event("customer.subscription.created", sub),
            self.event("invoice.paid" if status == "active" else "invoice.payment_failed", invoice),
            self.event("checkout.session.completed", self._public(session)),
        ]

    # --- Subscriptions ----------------------------------------------------------------------

    def subscription(
        self, customer: str, price: dict[str, Any], *, status: str = "active"
    ) -> dict[str, Any]:
        sid = _id("sub")
        sub = {
            "id": sid,
            "object": "subscription",
            "application": None,
            "application_fee_percent": None,
            "automatic_tax": {"enabled": False, "liability": None},
            "billing_cycle_anchor": self.now,
            "billing_mode": {"type": "classic", "flexible": None, "updated_at": None},
            "cancel_at": None,
            "cancel_at_period_end": False,
            "canceled_at": None,
            "cancellation_details": {"comment": None, "feedback": None, "reason": None},
            "collection_method": "charge_automatically",
            "created": self.now,
            "currency": price["currency"],
            "customer": customer,
            "days_until_due": None,
            "default_payment_method": None,
            "default_source": None,
            "default_tax_rates": [],
            "description": None,
            "discounts": None,
            "ended_at": None,
            "invoice_settings": {"issuer": {"type": "self"}},
            "items": {
                "object": "list",
                "data": [self._item(sid, price)],
                "has_more": False,
                "total_count": 1,
                "url": f"/v1/subscription_items?subscription={sid}",
            },
            "latest_invoice": None,
            "livemode": False,
            "metadata": {},
            "next_pending_invoice_item_invoice": None,
            "on_behalf_of": None,
            "pause_collection": None,
            "payment_settings": {
                "payment_method_options": None,
                "payment_method_types": None,
                "save_default_payment_method": "off",
            },
            "pending_invoice_item_interval": None,
            "pending_setup_intent": None,
            "pending_update": None,
            "schedule": None,
            "start_date": self.now,
            "status": status,
            "test_clock": None,
            "transfer_data": None,
            "trial_end": None,
            "trial_settings": {
                "end_behavior": {
                    "missing_payment_method": "create_invoice",
                    "billing_cycle_anchor": "now",
                }
            },
            "trial_start": None,
        }
        self.subscriptions[sid] = sub
        return sub

    def _item(self, sid: str, price: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": _id("si"),
            "object": "subscription_item",
            "created": self.now,
            "current_period_end": self.now + PERIOD,
            "current_period_start": self.now,
            "current_trial": None,
            "metadata": {},
            "price": dict(price),
            "quantity": 1,
            "subscription": sid,
            "tax_rates": [],
        }

    def _update_subscription(self, sid: str, form: dict[str, str]) -> httpx.Response:
        sub = self.subscriptions.get(sid)
        if sub is None:
            return self._error(404, "invalid_request_error", "resource_missing", "No such sub")
        if "cancel_at_period_end" in form:
            sub["cancel_at_period_end"] = form["cancel_at_period_end"] == "true"
        if "items[0][price]" in form:
            item = sub["items"]["data"][0]
            price = self.prices.get(form["items[0][price]"])
            if form.get("items[0][id]") != item["id"] or price is None:
                return self._error(400, "invalid_request_error", "resource_missing", "No such")
            old_amount = item["price"]["unit_amount"]
            item["price"] = dict(price)
            if form.get("proration_behavior") == "always_invoice":
                at = int(form.get("proration_date", self.now))
                charged = prorated(price["unit_amount"], item, at) - prorated(old_amount, item, at)
                self.invoice(sub, paid=True, amount=charged)
        return httpx.Response(200, json=sub)

    def _cancel_now(self, sid: str) -> httpx.Response:
        sub = self.subscriptions.get(sid)
        if sub is None:
            return self._error(404, "invalid_request_error", "resource_missing", "No such sub")
        if sub["status"] == "canceled":
            return self._error(400, "invalid_request_error", "resource_missing", "already canceled")
        sub.update(status="canceled", canceled_at=self.now, ended_at=self.now)
        return httpx.Response(200, json=sub)

    def _preview(self, form: dict[str, str]) -> httpx.Response:
        sub = self.subscriptions.get(form.get("subscription", ""))
        if sub is None or sub["customer"] != form.get("customer"):
            return self._error(400, "invalid_request_error", "resource_missing", "No such sub")
        item = sub["items"]["data"][0]
        price = self.prices.get(form.get("subscription_details[items][0][price]", ""))
        if form.get("subscription_details[items][0][id]") != item["id"] or price is None:
            return self._error(400, "invalid_request_error", "resource_missing", "No such")
        at = int(form.get("subscription_details[proration_date]", self.now))
        old = item["price"]

        def line(amount: int, proration: bool, line_price: dict[str, Any]) -> dict[str, Any]:
            return {
                "id": _id("il"),
                "object": "line_item",
                "amount": amount,
                "currency": sub["currency"],
                "description": None,
                "livemode": False,
                "parent": {
                    "invoice_item_details": None,
                    "subscription_item_details": {
                        "invoice_item": None,
                        "proration": proration,
                        "proration_details": {"credited_items": None},
                        "subscription": sub["id"],
                        "subscription_item": item["id"],
                    },
                    "type": "subscription_item_details",
                },
                "period": {"end": item["current_period_end"], "start": at},
                "pricing": {"price_details": {"price": line_price["id"]}, "type": "price_details"},
                "quantity": 1,
            }

        lines = [
            line(-prorated(old["unit_amount"], item, at), True, old),
            line(prorated(price["unit_amount"], item, at), True, price),
            line(price["unit_amount"], False, price),
        ]
        total = sum(x["amount"] for x in lines)
        preview = self.invoice(sub, paid=False, amount=total, store=False)
        preview.update(
            id=None,
            status="draft",
            lines={
                "object": "list",
                "data": lines,
                "has_more": False,
                "total_count": len(lines),
                "url": "/v1/invoices/upcoming/lines",
            },
        )
        return httpx.Response(200, json=preview)

    def set_status(self, sid: str, status: str, **changes: Any) -> dict[str, Any]:
        sub = self.subscriptions[sid]
        sub["status"] = status
        sub.update(changes)
        return sub

    # --- Invoices and events ----------------------------------------------------------------

    def invoice(
        self,
        sub: dict[str, Any],
        *,
        paid: bool,
        amount: int | None = None,
        store: bool = True,
    ) -> dict[str, Any]:
        item = sub["items"]["data"][0]
        amount = item["price"]["unit_amount"] if amount is None else amount
        iid = _id("in")
        invoice = {
            "id": iid,
            "object": "invoice",
            "account_country": "US",
            "account_name": "Stripe Docs",
            "account_tax_ids": None,
            "amount_due": amount,
            "amount_paid": amount if paid else 0,
            "amount_overpaid": 0,
            "amount_remaining": 0 if paid else amount,
            "amount_shipping": 0,
            "application": None,
            "attempt_count": 1,
            "attempted": True,
            "auto_advance": False,
            "automatic_tax": {"enabled": False, "liability": None, "status": None},
            "billing_reason": "subscription_create",
            "collection_method": "charge_automatically",
            "created": self.now,
            "currency": sub["currency"],
            "custom_fields": None,
            "customer": sub["customer"],
            "customer_address": None,
            "customer_email": "jennyrosen@example.com",
            "customer_name": "Jenny Rosen",
            "customer_phone": None,
            "customer_shipping": None,
            "customer_tax_exempt": "none",
            "customer_tax_ids": [],
            "default_payment_method": None,
            "default_source": None,
            "default_tax_rates": [],
            "description": None,
            "discounts": [],
            "due_date": None,
            "ending_balance": 0,
            "footer": None,
            "from_invoice": None,
            "hosted_invoice_url": f"https://invoice.stripe.com/i/{iid}",
            "invoice_pdf": f"https://pay.stripe.com/invoice/{iid}/pdf",
            "issuer": {"type": "self"},
            "last_finalization_error": None,
            "latest_revision": None,
            "lines": {
                "object": "list",
                "data": [],
                "has_more": False,
                "total_count": 0,
                "url": f"/v1/invoices/{iid}/lines",
            },
            "livemode": False,
            "metadata": {},
            "next_payment_attempt": None,
            "number": f"ABCD-{len(self.invoices) + 1:04d}",
            "on_behalf_of": None,
            "parent": {
                "quote_details": None,
                "subscription_details": {
                    "metadata": dict(sub["metadata"]),
                    "subscription": sub["id"],
                },
                "type": "subscription_details",
            },
            "period_end": item["current_period_end"],
            "period_start": item["current_period_start"],
            "receipt_number": None,
            "starting_balance": 0,
            "statement_descriptor": None,
            "status": "paid" if paid else "open",
            "status_transitions": {
                "finalized_at": self.now,
                "marked_uncollectible_at": None,
                "paid_at": self.now if paid else None,
                "voided_at": None,
            },
            "subtotal": amount,
            "subtotal_excluding_tax": amount,
            "test_clock": None,
            "total": amount,
            "total_discount_amounts": [],
            "total_excluding_tax": amount,
            "total_taxes": [],
            "webhooks_delivered_at": self.now,
        }
        if store:
            self.invoices[iid] = invoice
            sub["latest_invoice"] = iid
        return invoice

    def event(self, event_type: str, obj: dict[str, Any]) -> dict[str, Any]:
        eid = _id("evt")
        event = {
            "id": eid,
            "object": "event",
            "api_version": "2026-12-16.endive",
            "created": self.now,
            "data": {"object": json.loads(json.dumps(self._public(obj)))},
            "livemode": False,
            "pending_webhooks": 1,
            "request": {"id": None, "idempotency_key": None},
            "type": event_type,
        }
        self.events[eid] = event
        return event


def signed(
    event: dict[str, Any],
    *,
    secret: str = WEBHOOK_SECRET,
    t: int | None = None,
    body: bytes | None = None,
) -> tuple[bytes, dict[str, str]]:
    """The webhook Stripe would send for ``event``: the raw body and its headers."""
    raw = body if body is not None else json.dumps(event, indent=2).encode()
    stamp = int(time.time()) if t is None else t
    v1 = hmac.new(secret.encode(), f"{stamp}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, {"Stripe-Signature": f"t={stamp},v1={v1}", "Content-Type": "application/json"}
