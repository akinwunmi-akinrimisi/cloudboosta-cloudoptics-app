"""A fake Paystack API in test mode (an ``httpx`` transport) for the billing tests.

Install it with ``billing.providers.http.set_transport(fake.transport())``; nothing reaches
Paystack. Every answer copies the envelope and objects documented at docs-v2.paystack.com/docs/
api (read 25 Dec 2026): ``{"status": true, "message": ..., "data": ...}``; Initialize
Transaction, Verify Transaction, Create / List (``customer`` the customer's integer id,
``perPage`` default 50, ``page``, with ``meta``) / Fetch / Enable / Disable Subscription, and
Fetch Customer (``GET /customer/:email_or_code``, read 26 Dec 2026), with amounts in kobo and
``domain: "test"``. Errors are ``{"status": false, "message": ...}`` with a
4xx status. Paystack keeps one customer per email, so one payer paying twice is one customer.

Failure modes for the tests: ``refuse[path]`` answers every POST to ``path`` with that error
and does nothing; ``fail_once[path]`` answers the next N with 503 and does nothing;
``lose_answer[path]`` does the next N but answers 500 (the answer lost on the way back).
``clock`` fixes the time objects are stamped with (``paid_at``, ``createdAt``).

``pay(reference)`` stands in for the customer paying on the hosted page (``card`` names the
card's authorization code, one card by default): the transaction succeeds, the customer and the
subscription on the transaction's plan exist, charging that card and next due one billing
period later (``next_payment``, the Subscriptions guide's rule, read 26 Dec 2026), and the events
Paystack would send are returned (``charge.success`` and ``subscription.create``, with the
documented ``{"event": ..., "data": ...}`` payload); ``signed`` turns one into a webhook with
``Paystack-Signature`` (and the legacy ``x-paystack-signature``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import httpx

from cloudoptics.billing import catalogue

SECRET_KEY = "sk_test_" + "9" * 40
SIGNING_SECRET = "whsec_" + "7" * 32
INTERVAL = {"month": "monthly", "year": "annually"}


def iso(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _code(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


#: The time of day Paystack's documented subscriptions are next charged at, whatever time
#: they were made: Fetch Subscription's example, "createdAt": "2016-03-30T00:01:04.000Z",
#: "next_payment_date": "2016-04-28T07:00:00.000Z" (docs-v2.paystack.com/docs/api/subscription,
#: read 30 Dec 2026). So one payer's subscriptions due on the same day share one next payment
#: to the second (PR #228 review round 4).
CHARGED_AT = {"hour": 7, "minute": 0, "second": 0, "microsecond": 0}


def next_payment(created: datetime, interval: str) -> datetime:
    """When a subscription created at ``created`` is next charged: "billed on the same day,
    every month"; one "created on or between the 29th - 31st, will get billed on the 28th of
    every subsequent month" (docs-v2.paystack.com/docs/payments/subscriptions, read 26 Dec
    2026). A year: the same day a year later (29 February: the 28th). At ``CHARGED_AT`` UTC."""
    created = created.astimezone(UTC)
    if interval == "annually":
        day = min(created.day, 28) if created.month == 2 else created.day
        return created.replace(year=created.year + 1, day=day, **CHARGED_AT)
    month = created.month % 12 + 1
    year = created.year + (created.month == 12)
    return created.replace(year=year, month=month, day=min(created.day, 28), **CHARGED_AT)


def plan_object(price: catalogue.Price, plan_id: int) -> dict[str, Any]:
    return {
        "domain": "test",
        "name": f"{price.plan} {price.interval}",
        "plan_code": price.provider_ref,
        "description": None,
        "amount": price.amount_minor,
        "interval": INTERVAL[price.interval],
        "send_invoices": True,
        "send_sms": True,
        "hosted_page": False,
        "hosted_page_url": None,
        "hosted_page_summary": None,
        "currency": "NGN",
        "id": plan_id,
        "integration": 100032,
        "createdAt": "2016-03-29T22:42:50.000Z",
        "updatedAt": "2016-03-29T23:51:41.000Z",
    }


AUTH_CODE = "AUTH_6tmt288t0o"
AUTHORIZATION = {
    "authorization_code": AUTH_CODE,
    "bin": "408408",
    "last4": "4081",
    "exp_month": "12",
    "exp_year": "2030",
    "channel": "card",
    "card_type": "visa visa",
    "bank": "TEST BANK",
    "country_code": "NG",
    "brand": "visa",
    "reusable": True,
    "signature": "SIG_uSYN4fv1adlAuoij8QXh",
    "account_name": None,
}


@dataclass
class FakePaystack:
    plans: dict[str, dict[str, Any]] = field(default_factory=dict)
    transactions: dict[str, dict[str, Any]] = field(default_factory=dict)
    subscriptions: dict[str, dict[str, Any]] = field(default_factory=dict)
    customers: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    fail_with: int | None = None
    #: Paystack creates the subscription after the charge: off, ``pay`` leaves it to a later
    #: ``create_subscription_for`` (the out-of-order case).
    subscribe_on_pay: bool = True
    refuse: dict[str, int] = field(default_factory=dict)
    fail_once: dict[str, int] = field(default_factory=dict)
    lose_answer: dict[str, int] = field(default_factory=dict)
    clock: datetime | None = None

    def _now(self) -> datetime:
        return self.clock or datetime.now(UTC)

    def __post_init__(self) -> None:
        for n, price in enumerate(catalogue.load().prices):
            if price.provider == "paystack":
                self.plans[price.provider_ref] = plan_object(price, 1000 + n)

    # --- Transport --------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host != "api.paystack.co":
            return httpx.Response(404)
        if request.headers.get("authorization") != f"Bearer {SECRET_KEY}":
            return self._error(401, "Invalid key")
        if self.fail_with is not None:
            return self._error(self.fail_with, "Something went wrong")
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST":
            if path in self.refuse:
                return self._error(self.refuse[path], "Request refused")
            if self.fail_once.get(path):
                self.fail_once[path] -= 1
                return self._error(503, "Service unavailable")
            answer = self._post(path, body)
            if self.lose_answer.get(path):
                self.lose_answer[path] -= 1
                return self._error(500, "An error occurred")
            return answer
        if path.startswith("/transaction/verify/"):
            tx = self.transactions.get(path.rsplit("/", 1)[-1])
            if tx is None:
                return self._error(400, "Transaction reference not found")
            return self._ok("Verification successful", tx)
        if path.startswith("/customer/"):
            key = unquote(path.rsplit("/", 1)[-1])
            found = next(
                (c for c in self.customers.values() if key in (c["customer_code"], c["email"])),
                None,
            )
            if found is None:
                return self._error(404, "Customer not found")
            stamp = iso(self._now())
            return self._ok(
                "Customer retrieved",
                {
                    "transactions": [],
                    "subscriptions": [],
                    "authorizations": [],
                    **found,
                    "domain": "test",
                    "integration": 100032,
                    "identified": False,
                    "identifications": None,
                    "dedicated_account": None,
                    "total_transactions": 0,
                    "total_transaction_value": [],
                    "createdAt": stamp,
                    "updatedAt": stamp,
                    "created_at": stamp,
                    "updated_at": stamp,
                },
            )
        if path == "/subscription":
            customer = request.url.params.get("customer")
            per_page = int(request.url.params.get("perPage", "50"))
            page = int(request.url.params.get("page", "1"))
            found = [s for s in self.subscriptions.values() if str(s["customer"]["id"]) == customer]
            shown = found[(page - 1) * per_page : page * per_page]
            return httpx.Response(
                200,
                json={
                    "status": True,
                    "message": "Subscriptions retrieved",
                    "data": shown,
                    "meta": {
                        "total": len(found),
                        "skipped": (page - 1) * per_page,
                        "perPage": per_page,
                        "page": page,
                        "pageCount": max(1, -(-len(found) // per_page)),
                    },
                },
            )
        if path.startswith("/subscription/"):
            sub = self.subscriptions.get(path.rsplit("/", 1)[-1])
            if sub is None:
                return self._error(404, "Subscription not found")
            return self._ok("Subscription retrieved successfully", sub)
        return self._error(404, "Not found")

    def _post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/transaction/initialize":
            return self._initialize(body)
        if path == "/subscription":
            return self._create(body)
        if path in ("/subscription/disable", "/subscription/enable"):
            return self._toggle(body, path.endswith("enable"))
        return self._error(404, "Not found")

    @staticmethod
    def _ok(message: str, data: Any) -> httpx.Response:
        return httpx.Response(200, json={"status": True, "message": message, "data": data})

    @staticmethod
    def _error(status: int, message: str) -> httpx.Response:
        return httpx.Response(status, json={"status": False, "message": message})

    # --- Transactions -----------------------------------------------------------------------

    def _initialize(self, body: dict[str, Any]) -> httpx.Response:
        reference = body.get("reference", "")
        if reference in self.transactions:
            return self._error(400, "Duplicate Transaction Reference")
        plan = self.plans.get(body.get("plan", ""))
        if plan is None or body.get("currency") != "NGN" or not body.get("email"):
            return self._error(400, "Invalid plan")
        access = secrets.token_hex(8)
        now = self._now()
        self.transactions[reference] = {
            "id": 4099260516 + len(self.transactions),
            "domain": "test",
            "status": "abandoned",
            "reference": reference,
            "receipt_number": None,
            "amount": plan["amount"],  # "plan ... will override the amount"
            "message": None,
            "gateway_response": "The transaction was not completed",
            "paid_at": None,
            "created_at": iso(now),
            "channel": "card",
            "currency": "NGN",
            "ip_address": "197.210.54.33",
            "metadata": body.get("metadata", ""),
            "log": None,
            "fees": None,
            "fees_split": None,
            "authorization": {},
            "customer": {},
            "plan": plan["plan_code"],
            "split": {},
            "order_id": None,
            "paidAt": None,
            "createdAt": iso(now),
            "requested_amount": plan["amount"],
            "pos_transaction_data": None,
            "source": None,
            "fees_breakdown": None,
            "connect": None,
            "transaction_date": iso(now),
            "plan_object": plan,
            "subaccount": {},
            "_email": body["email"],
        }
        return self._ok(
            "Authorization URL created",
            {
                "authorization_url": f"https://checkout.paystack.com/{access}",
                "access_code": access,
                "reference": reference,
            },
        )

    def _customer(self, email: str) -> dict[str, Any]:
        if email not in self.customers:
            self.customers[email] = {
                "id": 181873746 + len(self.customers),
                "first_name": None,
                "last_name": None,
                "email": email,
                "customer_code": _code("CUS"),
                "phone": None,
                "metadata": None,
                "risk_action": "default",
                "international_format_phone": None,
            }
        return self.customers[email]

    def pay(
        self, reference: str, *, amount: int | None = None, card: str | None = None
    ) -> list[dict[str, Any]]:
        """The customer pays (with the card whose authorization code is ``card``): returns the
        events Paystack sends (``charge.success``, then ``subscription.create`` when the
        subscription exists)."""
        tx = self.transactions[reference]
        now = self._now()
        customer = self._customer(tx["_email"])
        tx.update(
            status="success",
            gateway_response="Successful",
            paid_at=iso(now),
            paidAt=iso(now),
            authorization=dict(AUTHORIZATION, authorization_code=card or AUTH_CODE),
            customer=dict(customer),
        )
        if amount is not None:
            tx["amount"] = amount
        events = [{"event": "charge.success", "data": self._public(tx)}]
        if self.subscribe_on_pay:
            events.append(self.create_subscription_for(reference))
        return events

    def create_subscription_for(self, reference: str) -> dict[str, Any]:
        tx = self.transactions[reference]
        plan = tx["plan_object"]
        sub = self._subscription(
            tx["customer"],
            plan,
            next_payment(self._now(), plan["interval"]),
            card=tx["authorization"]["authorization_code"],
        )
        return {"event": "subscription.create", "data": self._webhook_subscription(sub)}

    @staticmethod
    def _public(obj: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in obj.items() if not k.startswith("_")}

    # --- Subscriptions ----------------------------------------------------------------------

    def _subscription(
        self,
        customer: dict[str, Any],
        plan: dict[str, Any],
        next_payment: datetime,
        *,
        card: str = "",
    ) -> dict[str, Any]:
        code = _code("SUB")
        now = self._now()
        sub = {
            "invoices": [],
            "customer": {
                **customer,
                "domain": "test",
                "integration": 100032,
                "createdAt": iso(now),
                "updatedAt": iso(now),
            },
            "plan": dict(plan),
            "integration": 100032,
            "authorization": dict(AUTHORIZATION, authorization_code=card or AUTH_CODE),
            "domain": "test",
            "start": int(now.timestamp()),
            "status": "active",
            "quantity": 1,
            "amount": plan["amount"],
            "subscription_code": code,
            "email_token": secrets.token_hex(8)[:15],
            "easy_cron_id": None,
            "cron_expression": "0 0 28 * *",
            "next_payment_date": iso(next_payment),
            "open_invoice": None,
            "most_recent_invoice": None,
            "id": 9 + len(self.subscriptions),
            "createdAt": iso(now + timedelta(microseconds=len(self.subscriptions))),
            "updatedAt": iso(now),
        }
        self.subscriptions[code] = sub
        return sub

    @staticmethod
    def _webhook_subscription(sub: dict[str, Any]) -> dict[str, Any]:
        return {
            "domain": "test",
            "status": sub["status"],
            "subscription_code": sub["subscription_code"],
            "email_token": sub["email_token"],
            "amount": sub["amount"],
            "cron_expression": sub["cron_expression"],
            "next_payment_date": sub["next_payment_date"],
            "open_invoice": None,
            "createdAt": sub["createdAt"],
            "integration": 100032,
            "plan": sub["plan"],
            "authorization": sub["authorization"],
            "customer": sub["customer"],
            "invoices": [],
            "invoices_history": [],
            "invoice_limit": 0,
            "split_code": None,
            "most_recent_invoice": None,
            "created_at": sub["createdAt"],
        }

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        customer = next(
            (c for c in self.customers.values() if c["customer_code"] == body.get("customer")),
            None,
        )
        plan = self.plans.get(body.get("plan", ""))
        if customer is None or plan is None:
            return self._error(400, "Customer or plan not found")
        start = datetime.fromisoformat(str(body.get("start_date")).replace("Z", "+00:00"))
        sub = self._subscription(customer, plan, start, card=str(body.get("authorization", "")))
        return self._ok("Subscription successfully created", self._public(sub))

    def _toggle(self, body: dict[str, Any], enable: bool) -> httpx.Response:
        sub = self.subscriptions.get(body.get("code", ""))
        if sub is None or body.get("token") != sub["email_token"]:
            return self._error(400, "Subscription with code not found or already inactive")
        if enable:
            sub["status"] = "active"
            return httpx.Response(
                200, json={"status": True, "message": "Subscription enabled successfully"}
            )
        if sub["status"] not in ("active", "attention"):
            return self._error(400, "Subscription with code not found or already inactive")
        sub["status"] = "non-renewing"
        return httpx.Response(
            200, json={"status": True, "message": "Subscription disabled successfully"}
        )

    def event(self, event_type: str, code: str) -> dict[str, Any]:
        """A subscription or invoice event for subscription ``code``, as documented."""
        sub = self.subscriptions[code]
        if event_type.startswith("invoice."):
            # A renewal: the invoice is the subscription's most recent one when it is fetched.
            invoice = {
                "domain": "test",
                "invoice_code": _code("INV"),
                "amount": sub["amount"],
                "period_start": sub["next_payment_date"],
                "period_end": sub["next_payment_date"],
                "status": "success",
                "paid": True,
                "paid_at": sub["next_payment_date"],
                "description": None,
                "created_at": iso(self._now()),
            }
            sub["most_recent_invoice"] = dict(invoice)
            return {
                "event": event_type,
                "data": {
                    **invoice,
                    "authorization": sub["authorization"],
                    "subscription": {
                        "status": sub["status"],
                        "subscription_code": code,
                        "email_token": sub["email_token"],
                        "amount": sub["amount"],
                        "cron_expression": sub["cron_expression"],
                        "next_payment_date": sub["next_payment_date"],
                        "open_invoice": None,
                    },
                    "customer": sub["customer"],
                    "transaction": {
                        "reference": secrets.token_hex(8),
                        "status": "success",
                        "amount": sub["amount"],
                        "currency": "NGN",
                    },
                    "created_at": sub["createdAt"],
                },
            }
        return {"event": event_type, "data": self._webhook_subscription(sub)}


def signed(
    event: dict[str, Any],
    *,
    secret: str = SIGNING_SECRET,
    key: str = SECRET_KEY,
    t: int | None = None,
    body: bytes | None = None,
) -> tuple[bytes, dict[str, str]]:
    """The webhook Paystack would send: the raw body, ``Paystack-Signature`` and, while the
    integration has a secret key, the legacy ``x-paystack-signature``."""
    raw = body if body is not None else json.dumps(event).encode()
    stamp = int(time.time()) if t is None else t
    v1 = hmac.new(secret.encode(), f"{stamp}.".encode() + raw, hashlib.sha512).hexdigest()
    legacy = hmac.new(key.encode(), raw, hashlib.sha512).hexdigest()
    return raw, {
        "Paystack-Signature": f"t={stamp},v1=whk_3f9a1c2e:{v1}",
        "x-paystack-signature": legacy,
        "Content-Type": "application/json",
    }
