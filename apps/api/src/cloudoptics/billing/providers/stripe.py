"""Stripe (US dollars and pounds), in test mode only (ADR-032; docs read 25 Dec 2026).

- Checkout: a hosted Checkout Session in ``subscription`` mode for one catalogue Price
  (docs.stripe.com/api/checkout/sessions/create). Card details never reach us (PCI DSS SAQ A).
- Webhooks: ``Stripe-Signature`` checked on the raw body (``signatures.verify_stripe``); the
  body is then used for the event id only. The event is retrieved from the API
  (``GET /v1/events/{id}``) and the objects it names are retrieved too ("Retrieve objects via
  the API", docs.stripe.com/webhooks), so an amount, a price or a status in a body is never
  trusted.
- Plan changes: ``POST /v1/subscriptions/{id}`` on the one item. An upgrade is invoiced now
  (``proration_behavior=always_invoice``) and applies only if paid
  (``payment_behavior=pending_if_incomplete``); a downgrade is not prorated
  (``proration_behavior=none``) and the higher plan is kept to the end of the paid period by
  the state machine.
  The price of an upgrade is shown first from ``POST /v1/invoices/create_preview`` (the lines
  whose ``parent.subscription_item_details.proration`` is true), and the change is made with
  the same ``proration_date``, so the charge is the amount shown (docs.stripe.com/billing/
  subscriptions/prorations).
- Cancel: ``cancel_at_period_end=true`` (resume: ``false``), so a cancel never cuts a paid
  period. Ending a subscription now (a duplicate, or a deleted workspace's) is
  ``DELETE /v1/subscriptions/{id}``: "The customer won't be charged again".
- Checkout Sessions are created with ``subscription_data[billing_mode][type]=flexible`` (the
  recommended mode, set explicitly rather than left to the version's default) and an
  ``expires_at`` 31 minutes after our checkout record was created (Stripe's minimum is 30
  minutes after the session is created); the session's own ``expires_at`` is the checkout's
  local expiry, and a lapsed one is expired at Stripe (``POST /v1/checkout/sessions/{id}/expire``)
  by the outbox, whose retry reads the session first and expires it only if still open, under
  a key of its own attempt: a Stripe 500 saved under an earlier key is never replayed to it
  (STRIPE-EXPIRE-5XX). A session left open by its expire is a failure staff are told of.
- Every POST carries an ``Idempotency-Key`` (docs.stripe.com/api/idempotent_requests): Stripe
  saves the first response for a key and replays it, so each user action has its own key (a
  UUID, or the id of the record the action made); DELETE carries none ("Don't send idempotency
  keys in GET and DELETE requests"). Stripe "compares incoming parameters to those of the
  original request and errors if they're not the same" (``idempotency_error``), so a request
  sent under a key that a retry may send again takes every field from stored state, never from
  the clock or chance (STRIPE-IDEM, 1 Jan 2027): the checkout's ``expires_at`` runs from the
  checkout record's ``created_at``. A retry too late for that expiry is not sent at all
  (``CheckoutTooLateError``): the caller starts a new checkout with a new key, because changing
  the parameters under the old key is exactly what Stripe refuses. Whether it is too late is
  measured on one clock, the database's, which stamped the record (``RecordAge``): our host's
  wall clock never enters it. Had the first send been made at Stripe (its answer lost), that
  session's page was never given to anyone and it lapses by itself at its own ``expires_at``,
  at most 31 minutes after the record.
- ``Stripe-Version`` is pinned, so the shapes read here are the ones documented for it.
- The addresses webhooks come from are the setting ``billing_stripe_webhook_ips``.
"""

from __future__ import annotations

import hashlib
import json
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
    CheckoutTooLateError,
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

API = "https://api.stripe.com"
#: docs.stripe.com/api/versioning, read 25 Dec 2026: "The current version is 2026-12-16.endive".
VERSION = "2026-12-16.endive"
CHECKOUT_HOSTS = frozenset({"checkout.stripe.com"})
#: How long a Stripe checkout can be paid, from when our checkout record was created. Stripe's
#: minimum ``expires_at`` is 30 minutes after the session is created: one minute more leaves
#: room for the send and for the database's clock and Stripe's to differ.
CHECKOUT_MINUTES = 31
#: Stripe's shortest expiry: ``expires_at`` "can be anywhere from 30 minutes to 24 hours after
#: Checkout Session creation" (Create a Checkout Session, read 1 Jan 2027).
STRIPE_SHORTEST = timedelta(minutes=30)
#: A checkout is sent only while its expiry is at least this much over Stripe's shortest, on
#: the database's clock: so within 30 seconds of its record's ``created_at``, which is the
#: start of the request's transaction; later it is too late (``CheckoutTooLateError``). Our
#: host's clock does not enter (``RecordAge``); what is left is the database's clock against
#: Stripe's. Stripe refuses a send only if the database's clock is more than 30 seconds behind
#: Stripe's for the latest send (60 for the earliest); NTP-synced hosts are milliseconds apart
#: (ADR-032 sections 2 and 3).
CLOCK_MARGIN = timedelta(seconds=30)
#: Subscriptions Stripe has stopped: nothing more is charged.
_STOPPED = ("canceled", "incomplete_expired")

_ID = re.compile(r"(evt|cs|sub|in|si|cus|price)_[A-Za-z0-9_]{1,250}")
#: "Idempotency keys are up to 255 characters long" (Idempotent requests, read 1 Jan 2027).
KEY_MAX = 255


def _ref(value: object, prefix: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value) or not value.startswith(prefix):
        raise RefusedReadingError(f"Stripe answered an unexpected {prefix} id")
    return value


def _time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise RefusedReadingError("Stripe answered an unexpected timestamp")
    return datetime.fromtimestamp(value, UTC)


def checkout_expires_at(created_at: datetime) -> int:
    """A checkout's ``expires_at`` (Unix seconds): fixed by when its record was created, so every
    send of it is the same request (STRIPE-IDEM). A time without a time zone is refused:
    ``timestamp()`` would read it as the host's local time."""
    if created_at.utcoffset() is None:
        raise ValueError("a checkout's creation time must carry its time zone")
    return int(created_at.timestamp()) + CHECKOUT_MINUTES * 60


def expire_key(session_ref: str, attempt: int) -> str:
    """The idempotency key of one attempt to expire a session: a new one for each attempt, so a
    500 Stripe saved under an earlier attempt's key is never what a retry gets back. It comes
    from stored state (the session and the outbox's attempt count), never the clock or chance,
    so the same attempt sent again would be the same request (STRIPE-EXPIRE-5XX).

    Kept within Stripe's ``KEY_MAX`` characters: ``_ID`` takes a session id of up to 253
    characters (Stripe states no maximum today; its ids are about 66), so a key that would be
    longer names the session by the SHA-256 of its id instead (64 hex characters, one per id;
    review of PR #278, N2)."""
    key = f"expire-{session_ref}-{attempt}"
    if len(key) <= KEY_MAX:
        return key
    return f"expire-{hashlib.sha256(session_ref.encode()).hexdigest()}-{attempt}"


def _session_status(session: Mapping[str, Any], session_ref: str) -> CheckoutStatus:
    """What an expire found: the session read back (or answered), refused unless it is ours."""
    if session.get("object") != "checkout.session" or session.get("id") != session_ref:
        raise RefusedReadingError("Stripe answered another checkout session")
    _test_mode(session)
    status = session.get("status")
    if status == "expired":
        return "expired"
    return "complete" if status == "complete" else "open"


def _test_mode(obj: Mapping[str, Any]) -> None:
    if obj.get("livemode") is not False:
        raise RefusedReadingError("a live-mode Stripe object (only test mode is allowed)")


def _secret() -> str:
    return get_settings().billing_stripe_secret_key.get_secret_value()


async def _get(path: str) -> dict[str, Any]:
    return await http.call(
        "stripe", "GET", API + path, secret=_secret(), headers={"Stripe-Version": VERSION}
    )


async def _post(path: str, form: dict[str, str], key: str) -> dict[str, Any]:
    return await http.call(
        "stripe",
        "POST",
        API + path,
        secret=_secret(),
        headers={"Stripe-Version": VERSION, "Idempotency-Key": key},
        form=form,
    )


async def _delete(path: str) -> dict[str, Any]:
    """No idempotency key: Stripe says not to send one with DELETE (a repeat finds the
    subscription already canceled)."""
    return await http.call(
        "stripe", "DELETE", API + path, secret=_secret(), headers={"Stripe-Version": VERSION}
    )


def _price(obj: Mapping[str, Any]) -> catalogue.Price:
    """The catalogue price a Stripe price is, refused unless its amount, currency and interval
    are the catalogue's (a price edited in the dashboard is not silently accepted)."""
    price_id = _ref(obj.get("id"), "price_")
    found = catalogue.load(get_settings().billing_catalogue_json).by_ref("stripe", price_id)
    if found is None:
        raise RefusedReadingError("a Stripe price that is not in the catalogue")
    _test_mode(obj)
    recurring = obj.get("recurring")
    if (
        obj.get("unit_amount") != found.amount_minor
        or str(obj.get("currency", "")).upper() != found.currency
        or not isinstance(recurring, dict)
        or recurring.get("interval") != found.interval
        or recurring.get("interval_count") != 1
    ):
        raise RefusedReadingError("a Stripe price whose amount or interval is not the catalogue's")
    return found


def subscription_reading(sub: Mapping[str, Any], as_of: datetime) -> SubscriptionReading:
    if sub.get("object") != "subscription":
        raise RefusedReadingError("Stripe answered something other than a subscription")
    _test_mode(sub)
    items = sub.get("items")
    data = items.get("data") if isinstance(items, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise RefusedReadingError("a Stripe subscription without exactly one item")
    item = data[0]
    if item.get("quantity") != 1:
        raise RefusedReadingError("a Stripe subscription item with a quantity other than 1")
    price = item.get("price")
    if not isinstance(price, dict):
        raise RefusedReadingError("a Stripe subscription item without a price")
    status = state.from_stripe(str(sub.get("status")))
    period_end = _time(item.get("current_period_end"))
    # The renewal that failed is the one for the current period: it was due at its start.
    due_since = _time(item.get("current_period_start")) if status == "past_due" else None
    if status == "canceled":
        # Canceled now (non-payment, or by Stripe's settings) ends the paid time when it ended;
        # a cancel at the period end ends it there.
        period_end = _time(sub.get("ended_at")) or period_end
    return SubscriptionReading(
        subscription_ref=_ref(sub.get("id"), "sub_"),
        customer_ref=_ref(sub.get("customer"), "cus_"),
        status=status,
        cancel_at_period_end=sub.get("cancel_at_period_end") is True,
        period_end=period_end,
        price=_price(price),
        item_ref=_ref(item.get("id"), "si_"),
        as_of=as_of,
        due_since=due_since,
    )


_INVOICE_STATUS: dict[str, InvoiceStatus] = {
    "draft": "draft",
    "open": "open",
    "paid": "paid",
    "uncollectible": "uncollectible",
    "void": "void",
}


def invoice_reading(inv: Mapping[str, Any]) -> InvoiceReading:
    if inv.get("object") != "invoice":
        raise RefusedReadingError("Stripe answered something other than an invoice")
    _test_mode(inv)
    currency = str(inv.get("currency", "")).upper()
    if currency not in ("USD", "GBP"):
        raise RefusedReadingError("a Stripe invoice in a currency Stripe does not take here")
    status = _INVOICE_STATUS.get(str(inv.get("status")))
    due, paid = inv.get("amount_due"), inv.get("amount_paid")
    issued = _time(inv.get("created"))
    if status is None or not isinstance(due, int) or not isinstance(paid, int) or issued is None:
        raise RefusedReadingError("a Stripe invoice without a known status or amounts")
    parent = inv.get("parent")
    details = parent.get("subscription_details") if isinstance(parent, dict) else None
    sub = details.get("subscription") if isinstance(details, dict) else None
    number = inv.get("number")
    return InvoiceReading(
        ref=_ref(inv.get("id"), "in_"),
        number=number[:64] if isinstance(number, str) else None,
        status=status,
        currency=currency,  # type: ignore[arg-type]
        amount_due_minor=due,
        amount_paid_minor=paid,
        period_start=_time(inv.get("period_start")),
        period_end=_time(inv.get("period_end")),
        issued_at=issued,
        subscription_ref=_ref(sub, "sub_") if sub is not None else None,
        customer_ref=_ref(inv.get("customer"), "cus_") if inv.get("customer") else None,
    )


def checkout_reading(session: Mapping[str, Any]) -> CheckoutReading | None:
    """None for a session that is not one of ours (not subscription mode, no reference)."""
    if session.get("object") != "checkout.session":
        raise RefusedReadingError("Stripe answered something other than a checkout session")
    _test_mode(session)
    reference = session.get("client_reference_id")
    if session.get("mode") != "subscription" or not isinstance(reference, str):
        return None
    currency = str(session.get("currency", "")).upper()
    if currency not in ("USD", "GBP"):
        raise RefusedReadingError("a Stripe checkout in a currency Stripe does not take here")
    status = session.get("status")
    paid = session.get("payment_status") in ("paid", "no_payment_required")
    sub = session.get("subscription")
    customer = session.get("customer")
    amount = session.get("amount_total")
    return CheckoutReading(
        checkout_id=reference,
        session_ref=_ref(session.get("id"), "cs_"),
        status="complete"
        if status == "complete" and paid
        else "expired"
        if status == "expired"
        else "open",
        currency=currency,  # type: ignore[arg-type]
        amount_minor=amount if isinstance(amount, int) else None,
        customer_ref=_ref(customer, "cus_") if customer else None,
        subscription_ref=_ref(sub, "sub_") if sub else None,
    )


class Stripe:
    """Every capability of the Stripe plug-in."""

    # --- Webhooks ---------------------------------------------------------------------------

    def verify(self, headers: Mapping[str, str], body: bytes, now: int) -> WebhookEvent:
        secret = get_settings().billing_stripe_webhook_secret.get_secret_value()
        signatures.verify_stripe(headers.get("stripe-signature"), body, secret, now=now)
        try:
            event = json.loads(body)
        except ValueError:
            raise signatures.SignatureError("the body is not JSON") from None
        if not isinstance(event, dict) or event.get("object") != "event":
            raise signatures.SignatureError("the body is not a Stripe event")
        event_id = event.get("id")
        event_type = event.get("type")
        if not isinstance(event_id, str) or not _ID.fullmatch(event_id):
            raise signatures.SignatureError("the event has no id")
        if not event_id.startswith("evt_"):
            raise signatures.SignatureError("the event has no id")
        if not isinstance(event_type, str) or not re.fullmatch(r"[a-z_.]{1,100}", event_type):
            raise signatures.SignatureError("the event has no type")
        return WebhookEvent("stripe", event_id, event_type, event_id)

    async def read(self, event: WebhookEvent) -> Reading:
        """The event as Stripe has it, and the objects it names, read from the API."""
        found = await _get(f"/v1/events/{quote(event.object_ref, safe='')}")
        if found.get("id") != event.object_ref or found.get("object") != "event":
            raise RefusedReadingError("Stripe answered another event")
        _test_mode(found)
        event_type = str(found.get("type", ""))
        data = found.get("data")
        obj = data.get("object") if isinstance(data, dict) else None
        if not isinstance(obj, dict):
            return Reading()
        if event_type.startswith("checkout.session."):
            return await self._read_session(_ref(obj.get("id"), "cs_"))
        if event_type.startswith("customer.subscription."):
            return Reading(subscription=await self.fetch(_ref(obj.get("id"), "sub_")))
        if event_type.startswith("invoice."):
            invoice = invoice_reading(await _get(f"/v1/invoices/{_ref(obj.get('id'), 'in_')}"))
            sub = await self.fetch(invoice.subscription_ref) if invoice.subscription_ref else None
            return Reading(subscription=sub, invoice=invoice)
        return Reading()

    async def _read_session(self, session_id: str) -> Reading:
        session = await _get(f"/v1/checkout/sessions/{session_id}")
        checkout = checkout_reading(session)
        if checkout is None:
            return Reading()
        sub = invoice = None
        if checkout.subscription_ref and checkout.status == "complete":
            sub = await self.fetch(checkout.subscription_ref)
            # The first invoice: its own event may come before the workspace is known.
            if session.get("invoice"):
                invoice = invoice_reading(
                    await _get(f"/v1/invoices/{_ref(session.get('invoice'), 'in_')}")
                )
        return Reading(subscription=sub, invoice=invoice, checkout=checkout)

    # --- Checkout ---------------------------------------------------------------------------

    async def start(self, request: CheckoutRequest) -> CheckoutStarted:
        """Create the checkout's session, or, sent again under the same key (a retry), get
        Stripe's saved answer for it: every field comes from the request, the clock from none.
        Raises ``CheckoutTooLateError``, sending nothing, once the expiry the record fixes is
        no longer ``STRIPE_SHORTEST`` plus ``CLOCK_MARGIN`` ahead. "Ahead" is on the database's
        clock: the record's ``created_at`` plus its age (``RecordAge``), never our host's."""
        expires = checkout_expires_at(request.created_at)
        ahead = expires - (request.created_at.timestamp() + request.age.now())
        needed = (STRIPE_SHORTEST + CLOCK_MARGIN).total_seconds()
        if ahead < needed:
            raise CheckoutTooLateError(
                "the Stripe checkout is too old to send", late=needed - ahead
            )
        form = {
            "mode": "subscription",
            "line_items[0][price]": request.price.provider_ref,
            "line_items[0][quantity]": "1",
            "client_reference_id": request.checkout_id,
            "success_url": request.success_url,
            "cancel_url": request.cancel_url,
            "expires_at": str(expires),
            "metadata[checkout]": request.checkout_id,
            "metadata[workspace]": request.tenant_id,
            "subscription_data[metadata][checkout]": request.checkout_id,
            "subscription_data[metadata][workspace]": request.tenant_id,
            "subscription_data[billing_mode][type]": "flexible",
        }
        if request.customer_ref:
            form["customer"] = request.customer_ref
        session = await _post("/v1/checkout/sessions", form, key=f"checkout-{request.checkout_id}")
        if session.get("object") != "checkout.session":
            raise RefusedReadingError("Stripe answered something other than a checkout session")
        _test_mode(session)
        url = session.get("url")
        if not isinstance(url, str) or not _hosted(url, CHECKOUT_HOSTS):
            raise RefusedReadingError("Stripe answered a checkout page that is not Stripe's")
        if session.get("client_reference_id") != request.checkout_id:
            raise RefusedReadingError("Stripe answered another checkout")
        return CheckoutStarted(
            session_ref=_ref(session.get("id"), "cs_"),
            url=url,
            expires_at=_time(session.get("expires_at")),
        )

    async def expire(self, session_ref: str, *, attempt: int) -> CheckoutStatus:
        """Expire an open session so it can no longer be paid; ``attempt`` is the outbox's
        count of tries at it (1 for the first). Stripe "Returns an error if the Checkout Session
        has already expired or isn't in an expireable state": the session is then read, and its
        status (expired, or complete if it was paid first) returned. A session still open after
        the expire (refused for another reason, such as a key without write access) raises a
        ``ProviderError`` not worth retrying: it can still be paid, so staff are told.

        A retry (STRIPE-EXPIRE-5XX, 1 Jan 2027) never sends an earlier attempt's key again:
        Stripe saves a ``500`` under its key and "Retries with the same key return the saved
        response, including ``500`` errors" (Idempotent requests), so after one Stripe 500 the
        same key could only fail again. Nor does it send a new key blind: a 500's outcome is
        "indeterminate" and Stripe says "Don't retry with a new idempotency key until you've
        resolved the original outcome. Retrieve the relevant object" (Advanced error handling).
        So a retry first reads the session: expired (the earlier attempt did it) or complete
        (paid meanwhile) is returned as it is, and only a session still open is expired, under
        this attempt's own key (``expire_key``). Two expires of one session cannot do two
        things: Stripe expires only an ``open`` one and refuses any other."""
        if attempt < 1:
            raise ValueError("an attempt is counted from 1")
        path = f"/v1/checkout/sessions/{_ref(session_ref, 'cs_')}"
        if attempt > 1:
            status = _session_status(await _get(path), session_ref)
            if status != "open":
                return status
        try:
            session = await _post(f"{path}/expire", {}, key=expire_key(session_ref, attempt))
        except ProviderError as exc:
            if exc.retry:
                raise
            session = await _get(path)
        status = _session_status(session, session_ref)
        if status == "open":
            # Refused (a 4xx not worth retrying: a key without write access, a key Stripe will
            # not take), or answered, and the session can still be paid: that is a failure staff
            # are told of (the outbox closes it failed, ``task_failed``), never a finished
            # expire (review of PR #278, N3).
            raise ProviderError("the Stripe session is still open after its expire", retry=False)
        return status

    async def read_checkout(self, session_ref: str, checkout_id: str) -> Reading:
        reading = await self._read_session(_ref(session_ref, "cs_"))
        if reading.checkout is not None and reading.checkout.checkout_id != checkout_id:
            raise RefusedReadingError("Stripe answered another checkout")
        return reading

    # --- Subscriptions ----------------------------------------------------------------------

    async def fetch(self, subscription_ref: str) -> SubscriptionReading:
        sub = await _get(f"/v1/subscriptions/{_ref(subscription_ref, 'sub_')}")
        return subscription_reading(sub, datetime.now(UTC))

    async def preview(
        self, current: SubscriptionReading, price: catalogue.Price, *, upgrade: bool
    ) -> PlanPreview:
        """What the change charges now. A downgrade is not prorated: nothing now. An upgrade:
        the proration lines of Stripe's invoice preview for the change at ``proration_date``
        (now, to the second), which the change is then made with."""
        if not upgrade:
            return PlanPreview(amount_minor=0, currency=price.currency)
        if current.item_ref is None:
            raise ProviderError("the Stripe subscription has no item", retry=False)
        at = int(datetime.now(UTC).timestamp())
        form = {
            "customer": current.customer_ref,
            "subscription": current.subscription_ref,
            "subscription_details[items][0][id]": current.item_ref,
            "subscription_details[items][0][price]": price.provider_ref,
            "subscription_details[proration_behavior]": "always_invoice",
            "subscription_details[proration_date]": str(at),
        }
        # The one POST whose form holds the clock (``proration_date``): its key is new on every
        # call, so no retry ever sends it again under a key (a preview creates nothing; asking
        # again is a new preview at a new date, STRIPE-IDEM sweep).
        inv = await _post("/v1/invoices/create_preview", form, key=f"preview-{uuid.uuid4()}")
        if inv.get("object") != "invoice":
            raise RefusedReadingError("Stripe answered something other than an invoice")
        _test_mode(inv)
        if str(inv.get("currency", "")).upper() != price.currency:
            raise RefusedReadingError("a Stripe preview in another currency than the price")
        lines = inv.get("lines")
        data = lines.get("data") if isinstance(lines, dict) else None
        if not isinstance(data, list) or (isinstance(lines, dict) and lines.get("has_more")):
            raise RefusedReadingError("a Stripe preview whose lines cannot all be read")
        total = 0
        for line in data:
            parent = line.get("parent") if isinstance(line, dict) else None
            details = parent.get("subscription_item_details") if isinstance(parent, dict) else None
            amount = line.get("amount") if isinstance(line, dict) else None
            if isinstance(details, dict) and details.get("proration") is True:
                if not isinstance(amount, int) or isinstance(amount, bool):
                    raise RefusedReadingError("a Stripe proration line without an amount")
                total += amount
        return PlanPreview(amount_minor=max(total, 0), currency=price.currency, proration_date=at)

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
        if current.item_ref is None:
            raise ProviderError("the Stripe subscription has no item", retry=False)
        form = {
            "items[0][id]": current.item_ref,
            "items[0][price]": price.provider_ref,
            "proration_behavior": "always_invoice" if upgrade else "none",
        }
        if upgrade:
            form["payment_behavior"] = "pending_if_incomplete"
            if proration_date is not None:
                # The preview's date: the charge is the amount the admin was shown.
                form["proration_date"] = str(proration_date)
        sub = await _post(f"/v1/subscriptions/{current.subscription_ref}", form, key=key)
        return PlanChange(reading=subscription_reading(sub, datetime.now(UTC)))

    async def made_by_change(
        self, customer_ref: str, price: catalogue.Price, starts: datetime, since: datetime
    ) -> list[SubscriptionReading]:
        """A Stripe change is made in place: it never makes a new subscription."""
        return []

    async def end(self, subscription_ref: str) -> Ended:
        path = f"/v1/subscriptions/{_ref(subscription_ref, 'sub_')}"
        sub = await _get(path)
        if sub.get("id") != subscription_ref:
            raise RefusedReadingError("Stripe answered another subscription")
        if sub.get("status") in _STOPPED:
            return "already_ended"
        ended = await _delete(path)
        if ended.get("status") not in _STOPPED:
            raise ProviderError("the Stripe subscription was not canceled", retry=True)
        return "ended"

    async def _set_cancel(
        self, current: SubscriptionReading, cancel: bool, key: str
    ) -> SubscriptionReading:
        form = {"cancel_at_period_end": "true" if cancel else "false"}
        sub = await _post(f"/v1/subscriptions/{current.subscription_ref}", form, key=key)
        return subscription_reading(sub, datetime.now(UTC))

    async def cancel(self, current: SubscriptionReading, *, key: str) -> SubscriptionReading:
        return await self._set_cancel(current, True, key)

    async def resume(self, current: SubscriptionReading, *, key: str) -> SubscriptionReading:
        return await self._set_cancel(current, False, key)


def _hosted(url: str, hosts: frozenset[str]) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname in hosts and parts.port is None


class _CheckoutCapability:
    def __init__(self, impl: Stripe) -> None:
        self._impl = impl

    async def start(self, request: CheckoutRequest) -> CheckoutStarted:
        return await self._impl.start(request)

    async def read(self, session_ref: str, checkout_id: str) -> Reading:
        return await self._impl.read_checkout(session_ref, checkout_id)

    async def expire(self, session_ref: str, *, attempt: int) -> CheckoutStatus:
        return await self._impl.expire(session_ref, attempt=attempt)


def build() -> PaymentProvider:
    impl = Stripe()
    return PaymentProvider(
        name="stripe",
        currencies=("USD", "GBP"),
        intervals=("month", "year"),
        webhooks=impl,
        checkout=_CheckoutCapability(impl),
        subscriptions=impl,
        checkout_hosts=CHECKOUT_HOSTS,
    )
