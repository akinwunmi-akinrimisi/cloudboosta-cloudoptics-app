"""The Stripe and Paystack plug-ins against fakes that copy the documented shapes (ADR-032
section 2): what is sent, what is read, and what is refused. No database."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from cloudoptics.billing import catalogue
from cloudoptics.billing.providers import http, registry
from cloudoptics.billing.providers.base import (
    CheckoutRequest,
    ProviderError,
    RefusedReadingError,
)
from cloudoptics.billing.signatures import SignatureError
from cloudoptics.platform.settings import get_settings

from . import fake_paystack, fake_stripe

CAT = catalogue.load()
STARTER_USD = CAT.price("starter", "USD", "month")
GROWTH_USD = CAT.price("growth", "USD", "month")
STARTER_NGN = CAT.price("starter", "NGN", "month")
GROWTH_NGN = CAT.price("growth", "NGN", "month")
assert STARTER_USD and GROWTH_USD and STARTER_NGN and GROWTH_NGN


@pytest.fixture(autouse=True)
def keys(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "billing_stripe_secret_key", SecretStr(fake_stripe.SECRET_KEY))
    monkeypatch.setattr(s, "billing_stripe_webhook_secret", SecretStr(fake_stripe.WEBHOOK_SECRET))
    monkeypatch.setattr(s, "billing_paystack_secret_key", SecretStr(fake_paystack.SECRET_KEY))
    monkeypatch.setattr(
        s, "billing_paystack_webhook_secret", SecretStr(fake_paystack.SIGNING_SECRET)
    )
    monkeypatch.setattr(s, "billing_catalogue_json", "")


@pytest.fixture
def stripe() -> Iterator[fake_stripe.FakeStripe]:
    fake = fake_stripe.FakeStripe()
    http.set_transport(fake.transport())
    yield fake
    http.set_transport(None)


@pytest.fixture
def paystack() -> Iterator[fake_paystack.FakePaystack]:
    fake = fake_paystack.FakePaystack()
    http.set_transport(fake.transport())
    yield fake
    http.set_transport(None)


def request_for(price: catalogue.Price, email: str | None = None) -> CheckoutRequest:
    return CheckoutRequest(
        checkout_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        price=price,
        email=email,
        customer_ref=None,
        success_url="https://app.example/settings/billing?checkout=done",
        cancel_url="https://app.example/settings/billing",
    )


def lower(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


# --- Stripe ----------------------------------------------------------------------------------


async def test_stripe_checkout_sends_the_catalogue_price_and_no_email(
    stripe: fake_stripe.FakeStripe,
) -> None:
    provider = registry.get("stripe")
    req = request_for(STARTER_USD, email="person@example.com")
    before = int(time.time())  # read first: a slow runner only widens the margin
    started = await provider.checkout.start(req)
    assert started.url.startswith("https://checkout.stripe.com/")
    sent = stripe.requests[-1]
    form = {k: v[0] for k, v in parse_qs(sent.content.decode()).items()}
    assert form["mode"] == "subscription"
    assert form["line_items[0][price]"] == STARTER_USD.provider_ref
    assert form["line_items[0][quantity]"] == "1"
    assert form["client_reference_id"] == req.checkout_id
    assert form["subscription_data[metadata][workspace]"] == req.tenant_id
    assert "customer_email" not in form and "person@example.com" not in sent.content.decode()
    assert sent.headers["idempotency-key"] == f"checkout-{req.checkout_id}"
    assert sent.headers["stripe-version"] == "2026-12-16.endive"
    assert int(form["expires_at"]) >= before + 30 * 60  # Stripe's minimum


async def test_stripe_the_same_checkout_twice_is_the_same_session(
    stripe: fake_stripe.FakeStripe,
) -> None:
    provider = registry.get("stripe")
    req = request_for(STARTER_USD)
    first = await provider.checkout.start(req)
    again = await provider.checkout.start(req)
    assert first == again and len(stripe.sessions) == 1


async def test_stripe_a_checkout_page_on_another_host_is_refused(
    stripe: fake_stripe.FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = stripe._create_session

    def evil(form: dict[str, str]) -> httpx.Response:
        answer = real(form).json()
        answer["url"] = "https://checkout.stripe.com.evil.example/pay"
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(stripe, "_create_session", evil)
    with pytest.raises(RefusedReadingError):
        await registry.get("stripe").checkout.start(request_for(STARTER_USD))


async def _paid_stripe(stripe: fake_stripe.FakeStripe) -> tuple[CheckoutRequest, list[dict]]:
    req = request_for(STARTER_USD)
    started = await registry.get("stripe").checkout.start(req)
    return req, stripe.pay(started.session_ref)


async def test_stripe_reads_a_completed_checkout_from_the_api(
    stripe: fake_stripe.FakeStripe,
) -> None:
    req, events = await _paid_stripe(stripe)
    hooks = registry.get("stripe").webhooks
    body, headers = fake_stripe.signed(events[-1])
    event = hooks.verify(lower(headers), body, int(time.time()))
    assert (event.dedup_key, event.event_type) == (events[-1]["id"], "checkout.session.completed")
    reading = await hooks.read(event)
    assert reading.checkout is not None and reading.checkout.checkout_id == req.checkout_id
    assert reading.checkout.status == "complete"
    assert reading.subscription is not None
    assert reading.subscription.price == STARTER_USD
    assert reading.subscription.status == "active"


async def test_stripe_never_trusts_the_webhook_body(stripe: fake_stripe.FakeStripe) -> None:
    """A body naming another plan and amount (signed, as by a leaked secret) changes nothing:
    the subscription is read from the API."""
    _, events = await _paid_stripe(stripe)
    tampered = json.loads(json.dumps(events[0]))
    item = tampered["data"]["object"]["items"]["data"][0]
    item["price"]["id"] = CAT.price("scale", "USD", "month").provider_ref  # type: ignore[union-attr]
    item["price"]["unit_amount"] = 1
    tampered["data"]["object"]["status"] = "active"
    body, headers = fake_stripe.signed(tampered)
    hooks = registry.get("stripe").webhooks
    reading = await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert reading.subscription is not None and reading.subscription.price == STARTER_USD


async def test_stripe_an_event_id_stripe_does_not_have_is_an_error(
    stripe: fake_stripe.FakeStripe,
) -> None:
    forged = {"id": "evt_forged", "object": "event", "type": "invoice.paid", "data": {}}
    body, headers = fake_stripe.signed(forged)
    hooks = registry.get("stripe").webhooks
    event = hooks.verify(lower(headers), body, int(time.time()))
    with pytest.raises(ProviderError) as caught:
        await hooks.read(event)
    assert caught.value.status == 404 and not caught.value.retry


@pytest.mark.parametrize(
    "tamper",
    ["unknown_price", "amount", "currency", "interval", "livemode", "two_items", "quantity"],
)
async def test_stripe_subscriptions_we_cannot_trust_are_refused(
    stripe: fake_stripe.FakeStripe, tamper: str
) -> None:
    _, events = await _paid_stripe(stripe)
    sub = stripe.subscriptions[events[0]["data"]["object"]["id"]]
    item = sub["items"]["data"][0]
    if tamper == "unknown_price":
        item["price"]["id"] = "price_not_in_the_catalogue"
    elif tamper == "amount":
        item["price"]["unit_amount"] = 1
    elif tamper == "currency":
        item["price"]["currency"] = "eur"
    elif tamper == "interval":
        item["price"]["recurring"]["interval"] = "year"
    elif tamper == "livemode":
        sub["livemode"] = True
    elif tamper == "two_items":
        sub["items"]["data"].append(dict(item))
    else:
        item["quantity"] = 5
    with pytest.raises(RefusedReadingError):
        await registry.get("stripe").subscriptions.fetch(sub["id"])


async def test_stripe_invoice_events_read_the_invoice_without_personal_data(
    stripe: fake_stripe.FakeStripe,
) -> None:
    _, events = await _paid_stripe(stripe)
    body, headers = fake_stripe.signed(events[1])
    hooks = registry.get("stripe").webhooks
    reading = await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    invoice = reading.invoice
    assert invoice is not None
    assert (invoice.status, invoice.currency, invoice.amount_paid_minor) == (
        "paid",
        "USD",
        STARTER_USD.amount_minor,
    )
    assert "jenny" not in repr(invoice).lower()
    assert reading.subscription is not None


async def test_stripe_a_subscription_canceled_now_ends_when_it_ended(
    stripe: fake_stripe.FakeStripe,
) -> None:
    _, events = await _paid_stripe(stripe)
    sid = events[0]["data"]["object"]["id"]
    ended = int(time.time())
    stripe.set_status(sid, "canceled", ended_at=ended)
    reading = await registry.get("stripe").subscriptions.fetch(sid)
    assert reading.status == "canceled"
    assert reading.period_end is not None and int(reading.period_end.timestamp()) == ended


async def test_stripe_upgrade_is_invoiced_now_and_only_if_paid(
    stripe: fake_stripe.FakeStripe,
) -> None:
    _, events = await _paid_stripe(stripe)
    subs = registry.get("stripe").subscriptions
    current = await subs.fetch(events[0]["data"]["object"]["id"])
    change = await subs.change(current, GROWTH_USD, upgrade=True, key="change-1")
    form = parse_qs(stripe.requests[-1].content.decode())
    assert form["proration_behavior"] == ["always_invoice"]
    assert form["payment_behavior"] == ["pending_if_incomplete"]
    assert form["items[0][id]"] == [current.item_ref]
    assert stripe.requests[-1].headers["idempotency-key"] == "change-1"
    assert change.reading is not None and change.reading.price == GROWTH_USD


async def test_stripe_downgrade_is_not_prorated(stripe: fake_stripe.FakeStripe) -> None:
    _, events = await _paid_stripe(stripe)
    subs = registry.get("stripe").subscriptions
    current = await subs.fetch(events[0]["data"]["object"]["id"])
    await subs.change(current, STARTER_USD, upgrade=False, key="change-2")
    form = parse_qs(stripe.requests[-1].content.decode())
    assert form["proration_behavior"] == ["none"] and "payment_behavior" not in form


async def test_stripe_cancel_and_resume_at_the_period_end(stripe: fake_stripe.FakeStripe) -> None:
    _, events = await _paid_stripe(stripe)
    subs = registry.get("stripe").subscriptions
    current = await subs.fetch(events[0]["data"]["object"]["id"])
    canceled = await subs.cancel(current, key="cancel-1")
    assert canceled.cancel_at_period_end and canceled.status == "active"
    resumed = await subs.resume(canceled, key="resume-1")
    assert not resumed.cancel_at_period_end


async def test_stripe_errors_carry_no_secret_and_say_whether_to_retry(
    stripe: fake_stripe.FakeStripe,
) -> None:
    stripe.fail_with = 500
    with pytest.raises(ProviderError) as caught:
        await registry.get("stripe").subscriptions.fetch("sub_x")
    assert caught.value.retry and fake_stripe.SECRET_KEY not in str(caught.value)
    stripe.fail_with = 400
    with pytest.raises(ProviderError) as caught:
        await registry.get("stripe").subscriptions.fetch("sub_x")
    assert not caught.value.retry


async def test_without_a_key_nothing_is_called(
    stripe: fake_stripe.FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "billing_stripe_secret_key", SecretStr(""))
    with pytest.raises(ProviderError, match="not configured"):
        await registry.get("stripe").subscriptions.fetch("sub_x")
    assert stripe.requests == []


def test_stripe_webhook_with_a_bad_signature_is_refused() -> None:
    body, headers = fake_stripe.signed(
        {"id": "evt_1", "object": "event", "type": "x"},
        secret="whsec_other",  # noqa: S106 - a test value
    )
    with pytest.raises(SignatureError):
        registry.get("stripe").webhooks.verify(lower(headers), body, int(time.time()))


@pytest.mark.parametrize(
    "event",
    [
        {"id": "evt_1", "object": "event"},
        {"id": "cus_1", "object": "event", "type": "invoice.paid"},
        {"id": "evt_1", "object": "invoice", "type": "invoice.paid"},
        ["evt_1"],
    ],
)
def test_stripe_a_signed_body_that_is_not_an_event_is_refused(event: object) -> None:
    body = json.dumps(event).encode()
    _, headers = fake_stripe.signed({}, body=body)
    with pytest.raises(SignatureError):
        registry.get("stripe").webhooks.verify(lower(headers), body, int(time.time()))


# --- Paystack --------------------------------------------------------------------------------


async def test_paystack_checkout_sends_kobo_naira_the_plan_and_our_reference(
    paystack: fake_paystack.FakePaystack,
) -> None:
    req = request_for(STARTER_NGN, email="payer@example.com")
    started = await registry.get("paystack").checkout.start(req)
    assert started.url.startswith("https://checkout.paystack.com/")
    body = json.loads(paystack.requests[-1].content)
    assert body["amount"] == str(STARTER_NGN.amount_minor) == "100000"  # 1000.00 naira in kobo
    assert (body["currency"], body["plan"]) == ("NGN", STARTER_NGN.provider_ref)
    assert body["reference"] == started.session_ref == f"co-{req.checkout_id}"
    assert json.loads(body["metadata"]) == {"checkout": req.checkout_id, "workspace": req.tenant_id}


async def test_paystack_the_same_checkout_cannot_start_twice(
    paystack: fake_paystack.FakePaystack,
) -> None:
    req = request_for(STARTER_NGN, email="payer@example.com")
    await registry.get("paystack").checkout.start(req)
    with pytest.raises(ProviderError) as caught:
        await registry.get("paystack").checkout.start(req)
    assert caught.value.status == 400


async def test_paystack_checkout_needs_an_email(paystack: fake_paystack.FakePaystack) -> None:
    with pytest.raises(ProviderError):
        await registry.get("paystack").checkout.start(request_for(STARTER_NGN))
    assert paystack.requests == []


async def _paid_paystack(
    paystack: fake_paystack.FakePaystack, **pay: int
) -> tuple[CheckoutRequest, list[dict]]:
    req = request_for(STARTER_NGN, email="payer@example.com")
    started = await registry.get("paystack").checkout.start(req)
    return req, paystack.pay(started.session_ref, **pay)


async def test_paystack_charge_success_is_verified_with_paystack(
    paystack: fake_paystack.FakePaystack,
) -> None:
    req, events = await _paid_paystack(paystack)
    hooks = registry.get("paystack").webhooks
    body, headers = fake_paystack.signed(events[0])
    event = hooks.verify(lower(headers), body, int(time.time()))
    assert event.object_ref == f"co-{req.checkout_id}"
    reading = await hooks.read(event)
    assert paystack.requests[-2].url.path == f"/transaction/verify/co-{req.checkout_id}"
    checkout = reading.checkout
    assert checkout is not None and checkout.checkout_id == req.checkout_id
    assert (checkout.status, checkout.amount_minor) == ("paid", STARTER_NGN.amount_minor)
    # The subscription is not chosen here: the payer's live subscriptions created after the
    # payment are named, and the service binds the one on the checkout's plan (review B1).
    assert reading.subscription is None
    assert [c.price for c in reading.candidates] == [STARTER_NGN]
    assert reading.candidates[0].subscription_ref == events[1]["data"]["subscription_code"]
    assert reading.invoice is not None and reading.invoice.amount_paid_minor == 100000


async def test_paystack_never_trusts_the_webhook_amount(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """The body says the full amount; Paystack's Verify says what was really paid."""
    _, events = await _paid_paystack(paystack, amount=5000)
    tampered = json.loads(json.dumps(events[0]))
    tampered["data"]["amount"] = STARTER_NGN.amount_minor
    body, headers = fake_paystack.signed(tampered)
    hooks = registry.get("paystack").webhooks
    reading = await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert reading.checkout is not None and reading.checkout.amount_minor == 5000


@pytest.mark.parametrize("tamper", ["domain", "currency"])
async def test_paystack_transactions_we_cannot_trust_are_refused(
    paystack: fake_paystack.FakePaystack, tamper: str
) -> None:
    req, events = await _paid_paystack(paystack)
    tx = paystack.transactions[f"co-{req.checkout_id}"]
    tx["domain" if tamper == "domain" else "currency"] = "live" if tamper == "domain" else "USD"
    body, headers = fake_paystack.signed(events[0])
    hooks = registry.get("paystack").webhooks
    with pytest.raises(RefusedReadingError):
        await hooks.read(hooks.verify(lower(headers), body, int(time.time())))


@pytest.mark.parametrize("tamper", ["unknown_plan", "amount", "interval", "domain"])
async def test_paystack_subscriptions_we_cannot_trust_are_refused(
    paystack: fake_paystack.FakePaystack, tamper: str
) -> None:
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    sub = paystack.subscriptions[code]
    if tamper == "unknown_plan":
        sub["plan"]["plan_code"] = "PLN_unknown"
    elif tamper == "amount":
        sub["plan"]["amount"] = 1
    elif tamper == "interval":
        sub["plan"]["interval"] = "weekly"
    else:
        sub["domain"] = "live"
    with pytest.raises(RefusedReadingError):
        await registry.get("paystack").subscriptions.fetch(code)


async def test_paystack_subscription_and_invoice_events_name_the_subscription(
    paystack: fake_paystack.FakePaystack,
) -> None:
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    hooks = registry.get("paystack").webhooks
    for event_type in ("subscription.create", "subscription.not_renew", "invoice.update"):
        body, headers = fake_paystack.signed(paystack.event(event_type, code))
        event = hooks.verify(lower(headers), body, int(time.time()))
        assert event.object_ref == code
        reading = await hooks.read(event)
        assert reading.subscription is not None
        assert reading.subscription.subscription_ref == code


def test_paystack_dedup_key_is_the_body_hash_and_bad_references_are_dropped() -> None:
    hooks = registry.get("paystack").webhooks
    event = {"event": "charge.success", "data": {"reference": "bad reference/../x"}}
    body, headers = fake_paystack.signed(event)
    first = hooks.verify(lower(headers), body, int(time.time()))
    _, headers_again = fake_paystack.signed(event, t=int(time.time()) - 10)
    again = hooks.verify(lower(headers_again), body, int(time.time()))
    assert first.dedup_key == again.dedup_key and first.dedup_key.startswith("sha256:")
    assert first.object_ref == ""


async def test_paystack_change_disables_first_then_starts_the_new_plan_at_the_next_payment(
    paystack: fake_paystack.FakePaystack,
) -> None:
    _, events = await _paid_paystack(paystack)
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(events[1]["data"]["subscription_code"])
    change = await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    posts = [r for r in paystack.requests if r.method == "POST"]
    assert [r.url.path for r in posts[-2:]] == ["/subscription/disable", "/subscription"]
    created = json.loads(posts[-1].content)
    assert created["plan"] == GROWTH_NGN.provider_ref
    assert change.reading is None and change.scheduled_ref
    assert change.starts_at == current.period_end
    # A month on: Paystack bills a monthly plan on the day of the month it was created.
    assert timedelta(days=27) <= change.starts_at - current.as_of <= timedelta(days=32)  # type: ignore[operator]


async def test_paystack_cancel_keeps_the_paid_period(paystack: fake_paystack.FakePaystack) -> None:
    _, events = await _paid_paystack(paystack)
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(events[1]["data"]["subscription_code"])
    canceled = await subs.cancel(current, key="k")
    assert (canceled.status, canceled.cancel_at_period_end) == ("active", True)
    resumed = await subs.resume(canceled, key="k")
    assert (resumed.status, resumed.cancel_at_period_end) == ("active", False)


# --- Review round 1 ---------------------------------------------------------------------------


async def test_stripe_checkout_is_flexible_billing_and_says_when_it_expires(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """Billing mode ``flexible`` is set explicitly (docs.stripe.com/billing/subscriptions/
    billing-mode), and the session's own ``expires_at`` is returned, so the checkout lapses
    here exactly when it does at Stripe (review S5)."""
    started = await registry.get("stripe").checkout.start(request_for(STARTER_USD))
    form = {k: v[0] for k, v in parse_qs(stripe.requests[-1].content.decode()).items()}
    assert form["subscription_data[billing_mode][type]"] == "flexible"
    session = stripe.sessions[started.session_ref]
    assert started.expires_at is not None
    assert int(started.expires_at.timestamp()) == session["expires_at"] == int(form["expires_at"])


async def test_stripe_expires_an_open_checkout_and_reports_a_paid_one(
    stripe: fake_stripe.FakeStripe,
) -> None:
    checkout = registry.get("stripe").checkout
    started = await checkout.start(request_for(STARTER_USD))
    assert await checkout.expire(started.session_ref) == "expired"
    sent = stripe.requests[-1]
    assert (sent.method, sent.url.path) == (
        "POST",
        f"/v1/checkout/sessions/{started.session_ref}/expire",
    )
    session = stripe.sessions[started.session_ref]
    assert (session["status"], session["url"]) == ("expired", None)
    assert await checkout.expire(started.session_ref) == "expired"  # already: no error
    paid = await checkout.start(request_for(STARTER_USD))
    stripe.pay(paid.session_ref)
    assert await checkout.expire(paid.session_ref) == "complete"


async def test_stripe_ends_a_subscription_now_with_no_idempotency_key(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """``DELETE /v1/subscriptions/{id}`` cancels at once and the customer is not charged again;
    Stripe says not to send an idempotency key with DELETE."""
    _, events = await _paid_stripe(stripe)
    sid = events[0]["data"]["object"]["id"]
    subs = registry.get("stripe").subscriptions
    assert await subs.end(sid) == "ended"
    deleted = stripe.requests[-1]
    assert (deleted.method, deleted.url.path) == ("DELETE", f"/v1/subscriptions/{sid}")
    assert "idempotency-key" not in deleted.headers
    assert stripe.subscriptions[sid]["status"] == "canceled"
    calls = len(stripe.requests)
    assert await subs.end(sid) == "already_ended"
    assert [r.method for r in stripe.requests[calls:]] == ["GET"]


async def test_stripe_preview_is_the_proration_lines_and_the_change_uses_its_date(
    stripe: fake_stripe.FakeStripe,
) -> None:
    _, events = await _paid_stripe(stripe)
    sid = events[0]["data"]["object"]["id"]
    item = stripe.subscriptions[sid]["items"]["data"][0]
    item["current_period_start"] -= 15 * 24 * 3600
    item["current_period_end"] -= 15 * 24 * 3600
    subs = registry.get("stripe").subscriptions
    current = await subs.fetch(sid)
    preview = await subs.preview(current, GROWTH_USD, upgrade=True)
    asked = parse_qs(stripe.requests[-1].content.decode())
    assert stripe.requests[-1].url.path == "/v1/invoices/create_preview"
    assert asked["subscription_details[items][0][id]"] == [current.item_ref]
    assert asked["subscription_details[items][0][price]"] == [GROWTH_USD.provider_ref]
    assert asked["subscription_details[proration_behavior]"] == ["always_invoice"]
    at = preview.proration_date
    assert at is not None and asked["subscription_details[proration_date]"] == [str(at)]
    expected = fake_stripe.prorated(GROWTH_USD.amount_minor, item, at) - fake_stripe.prorated(
        STARTER_USD.amount_minor, item, at
    )
    assert (preview.amount_minor, preview.currency) == (expected, "USD")
    await subs.change(current, GROWTH_USD, upgrade=True, key="change-p", proration_date=at)
    assert parse_qs(stripe.requests[-1].content.decode())["proration_date"] == [str(at)]
    charged = stripe.invoices[stripe.subscriptions[sid]["latest_invoice"]]["amount_due"]
    assert charged == expected


async def test_stripe_a_reused_key_with_other_parameters_is_refused(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """The fake copies Stripe's documented check: the same key with other parameters is an
    ``idempotency_error``, so a test cannot pass by reusing a key."""
    _, events = await _paid_stripe(stripe)
    subs = registry.get("stripe").subscriptions
    current = await subs.fetch(events[0]["data"]["object"]["id"])
    await subs.cancel(current, key="same")
    with pytest.raises(ProviderError) as caught:
        await subs.resume(current, key="same")
    assert caught.value.code == "idempotency_error" and not caught.value.retry


async def test_paystack_names_only_subscriptions_created_after_the_payment(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """Review B1: one payer (one email, one Paystack customer) with an older subscription: a
    new payment names only what was created at or after it, oldest first."""
    from datetime import UTC, datetime

    clock = datetime.now(UTC).replace(microsecond=0)
    paystack.clock = clock
    older, _ = await _paid_paystack(paystack)
    paystack.clock = clock + timedelta(seconds=30)
    req, events = await _paid_paystack(paystack)
    hooks = registry.get("paystack").webhooks
    body, headers = fake_paystack.signed(events[0])
    reading = await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert len(paystack.customers) == 1 and len(paystack.subscriptions) == 2
    assert [c.subscription_ref for c in reading.candidates] == [
        events[1]["data"]["subscription_code"]
    ]
    assert older.checkout_id != req.checkout_id
    listed = [r for r in paystack.requests if r.url.path == "/subscription" and r.method == "GET"]
    assert listed[-1].url.params["perPage"] == "50"


async def test_paystack_a_charge_that_is_not_a_checkout_is_not_read_further(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """A renewal's ``charge.success`` names no subscription and no checkout of ours: nothing is
    taken from it (the renewal is read from the subscription's ``invoice.update``)."""
    _, events = await _paid_paystack(paystack)
    tx = dict(paystack.transactions[events[0]["data"]["reference"]])
    tx["reference"] = "T685312322670591"
    paystack.transactions["T685312322670591"] = tx
    event = {"event": "charge.success", "data": {**events[0]["data"], "reference": tx["reference"]}}
    body, headers = fake_paystack.signed(event)
    hooks = registry.get("paystack").webhooks
    reading = await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert (reading.checkout, reading.subscription, reading.invoice, reading.candidates) == (
        None,
        None,
        None,
        (),
    )


async def test_paystack_end_disables_a_live_subscription_once(
    paystack: fake_paystack.FakePaystack,
) -> None:
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    subs = registry.get("paystack").subscriptions
    assert await subs.end(code) == "ended"
    assert paystack.subscriptions[code]["status"] == "non-renewing"
    calls = len(paystack.requests)
    assert await subs.end(code) == "already_ended"
    assert [r.method for r in paystack.requests[calls:]] == ["GET"]


async def test_paystack_change_reuses_the_subscription_it_created(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """Review S4: Paystack created the new subscription but the answer was lost. It is found
    (same customer, plan and start date, created since the change began) and taken as the
    change; running the change again reuses it rather than making a second one."""
    _, events = await _paid_paystack(paystack)
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(events[1]["data"]["subscription_code"])
    paystack.lose_answer["/subscription"] = 1
    change = await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert change.scheduled_ref in paystack.subscriptions
    assert change.scheduled_ref != current.subscription_ref
    again = await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert again.scheduled_ref == change.scheduled_ref
    assert len(paystack.subscriptions) == 2
    creates = [r for r in paystack.requests if r.method == "POST" and r.url.path == "/subscription"]
    assert len(creates) == 1
    # Without ``since`` nothing is taken as already made (an older subscription of the payer
    # on the same plan is never mistaken for this change).
    paystack.subscriptions[current.subscription_ref]["status"] = "active"
    await subs.change(current, GROWTH_NGN, upgrade=True, key="k")
    assert len(paystack.subscriptions) == 3


async def test_paystack_change_with_no_answer_leaves_the_old_plan_disabled_for_the_retry(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """When creating gets no answer, whether it was made is unknown: the old subscription is
    not enabled again (both could then charge); the retry finishes the change."""
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(code)
    paystack.fail_once["/subscription"] = 1
    with pytest.raises(ProviderError) as caught:
        await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert caught.value.retry and caught.value.undone is None
    assert paystack.subscriptions[code]["status"] == "non-renewing"
    change = await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert change.scheduled_ref and len(paystack.subscriptions) == 2
    # On the last attempt, no answer is treated as a failure: the old plan is enabled again.
    third = await subs.fetch(change.scheduled_ref)
    paystack.subscriptions[code]["status"] = "active"
    paystack.subscriptions.pop(change.scheduled_ref)
    paystack.fail_once["/subscription"] = 1
    with pytest.raises(ProviderError) as caught:
        await subs.change(
            current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of, final=True
        )
    assert caught.value.undone is True and paystack.subscriptions[code]["status"] == "active"
    assert third.price == GROWTH_NGN


async def test_paystack_change_enables_the_old_plan_again_when_the_new_one_fails(
    paystack: fake_paystack.FakePaystack,
) -> None:
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(code)
    paystack.refuse["/subscription"] = 400
    with pytest.raises(ProviderError) as caught:
        await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert not caught.value.retry and caught.value.undone is True
    assert paystack.subscriptions[code]["status"] == "active"
    paystack.refuse["/subscription/enable"] = 400
    with pytest.raises(ProviderError) as caught:
        await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert caught.value.undone is False
    assert paystack.subscriptions[code]["status"] == "non-renewing"


async def test_an_answer_over_the_cap_is_not_read_whole() -> None:
    """Review nit: the 1 MiB cap holds while the answer streams in (no length sent)."""
    sent = 0

    async def chunks():  # type: ignore[no-untyped-def]
        nonlocal sent
        for _ in range(64):  # 4 MiB in all
            sent += 1
            yield b" " * (64 * 1024)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=chunks())

    http.set_transport(httpx.MockTransport(answer))
    try:
        with pytest.raises(ProviderError, match="too much"):
            await http.call("stripe", "GET", "https://api.stripe.com/v1/x", secret="sk_test_x")  # noqa: S106 - a test value
    finally:
        http.set_transport(None)
    assert sent <= 18, sent


def test_providers_by_currency() -> None:
    assert registry.for_currency("NGN").name == "paystack"
    assert registry.for_currency("GBP").name == "stripe"
    with pytest.raises(registry.UnknownProviderError):
        registry.get("paypal")
