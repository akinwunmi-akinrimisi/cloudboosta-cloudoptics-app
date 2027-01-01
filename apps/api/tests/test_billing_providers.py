"""The Stripe and Paystack plug-ins against fakes that copy the documented shapes (ADR-032
section 2): what is sent, what is read, and what is refused. No database."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from cloudoptics.billing import catalogue
from cloudoptics.billing.providers import base as provider_base
from cloudoptics.billing.providers import http, registry
from cloudoptics.billing.providers import stripe as stripe_plugin
from cloudoptics.billing.providers.base import (
    CheckoutRequest,
    CheckoutTooLateError,
    ProviderError,
    RecordAge,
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


def request_for(
    price: catalogue.Price,
    email: str | None = None,
    created_at: datetime | None = None,
    age: float = 0.0,
) -> CheckoutRequest:
    """A checkout request whose record is ``age`` seconds old now (on the database's clock)."""
    return CheckoutRequest(
        checkout_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        price=price,
        email=email,
        customer_ref=None,
        success_url="https://app.example/settings/billing?checkout=done",
        cancel_url="https://app.example/settings/billing",
        created_at=created_at or datetime.now(UTC),
        age=RecordAge.read(age),
    )


def lower(headers: dict[str, str]) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


# --- Stripe ----------------------------------------------------------------------------------


async def test_stripe_checkout_sends_the_catalogue_price_and_no_email(
    stripe: fake_stripe.FakeStripe,
) -> None:
    provider = registry.get("stripe")
    req = request_for(STARTER_USD, email="person@example.com")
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
    # 31 minutes after the checkout record, not after the send (STRIPE-IDEM).
    assert int(form["expires_at"]) == int(req.created_at.timestamp()) + 31 * 60


async def test_stripe_the_same_checkout_twice_is_the_same_session(
    stripe: fake_stripe.FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retried start (after a timeout, or a second click) sends the same parameters under
    the same key, whatever second it is sent in, so Stripe replays the first session instead
    of refusing the retry with ``idempotency_error`` (STRIPE-IDEM: the CI flake of 1 Jan 2027
    was two calls either side of a second). Both our clocks move: the wall clock and the one
    the record's age is kept on."""
    provider = registry.get("stripe")
    made = datetime.now(UTC)
    fake_stripe.our_monotonic(monkeypatch, 0, 0, 1, 20)  # read, then the three sends
    req = request_for(STARTER_USD, created_at=made)
    fake_stripe.our_clock(
        monkeypatch, made, made + timedelta(seconds=1), made + timedelta(seconds=20)
    )
    first = await provider.checkout.start(req)
    again = await provider.checkout.start(req)  # one second later
    late = await provider.checkout.start(req)  # twenty seconds later
    assert first == again == late and len(stripe.sessions) == 1
    posts = [r for r in stripe.requests if r.method == "POST"]
    assert len(posts) == 3 and len({(r.content, r.headers["idempotency-key"]) for r in posts}) == 1


async def test_stripe_checkout_expiry_is_fixed_by_the_record_not_the_clock(
    stripe: fake_stripe.FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``expires_at`` is 31 minutes after the checkout record was created, whenever it is sent
    (STRIPE-IDEM): the same record gives the same request."""
    made = datetime(2027, 1, 1, 4, 30, 0, 999_999, tzinfo=UTC)
    stripe.now = int(made.timestamp())
    req = request_for(STARTER_USD, created_at=made)
    for sent_after in (0.0, 0.5, 28.5):  # the record has 0.999999 s past its second
        fake_stripe.our_clock(monkeypatch, made + timedelta(seconds=sent_after))
        aged = dataclasses.replace(req, age=RecordAge.read(sent_after))
        await registry.get("stripe").checkout.start(aged)
        form = {k: v[0] for k, v in parse_qs(stripe.requests[-1].content.decode()).items()}
        assert form["expires_at"] == str(int(made.timestamp()) + 31 * 60)
    assert len(stripe.sessions) == 1


@pytest.mark.parametrize(
    ("age", "sent"),
    [(0, True), (30, True), (31, False), (120, False), (31 * 60, False), (24 * 3600, False)],
)
async def test_stripe_a_checkout_too_old_for_its_expiry_is_never_sent(
    stripe: fake_stripe.FakeStripe, monkeypatch: pytest.MonkeyPatch, age: int, sent: bool
) -> None:
    """A send later than 30 seconds after the record would carry an ``expires_at`` less than 30
    minutes and 30 seconds ahead: within the clocks' margin of Stripe's minimum (30 minutes),
    and past it from 60 seconds (the fake then refuses it, as Stripe does). Nothing is sent and
    ``CheckoutTooLateError`` says to start a new checkout: the key is never sent with other
    parameters (STRIPE-IDEM). It says how late it was, for the log line."""
    monkeypatch.setattr(provider_base, "monotonic", lambda: 0.0)  # stopped: the exact boundary
    made = datetime.now(UTC).replace(microsecond=0)
    stripe.now = int(made.timestamp()) + age  # Stripe's clock agrees with the database's
    req = request_for(STARTER_USD, created_at=made, age=age)
    if sent:
        await registry.get("stripe").checkout.start(req)
        assert len(stripe.sessions) == 1
        return
    with pytest.raises(CheckoutTooLateError) as caught:
        await registry.get("stripe").checkout.start(req)
    assert (caught.value.code, caught.value.retry) == ("checkout_too_late", False)
    assert caught.value.late == age - 30  # seconds past the last moment to send
    assert stripe.requests == [] and stripe.sessions == {}


@pytest.mark.parametrize("ours_ahead", [-3600, -60, 30, 45, 60, 3600])
async def test_stripe_our_wall_clock_never_decides_whether_a_checkout_is_too_late(
    stripe: fake_stripe.FakeStripe, monkeypatch: pytest.MonkeyPatch, ours_ahead: int
) -> None:
    """Review S1: the record is stamped by the database's clock, so its age is measured on that
    clock (``RecordAge``), never against our host's. With our wall clock an hour, a minute or
    30-60 seconds away from the database's, a new record is sent and a 31-second-old one is
    not."""
    fake_stripe.our_clock(monkeypatch, datetime.now(UTC) + timedelta(seconds=ours_ahead))
    made = datetime.now(UTC)
    await registry.get("stripe").checkout.start(request_for(STARTER_USD, created_at=made))
    assert len(stripe.sessions) == 1
    with pytest.raises(CheckoutTooLateError):
        await registry.get("stripe").checkout.start(
            request_for(STARTER_USD, created_at=made, age=31)
        )
    assert len(stripe.sessions) == 1


def test_a_checkout_time_without_a_time_zone_is_refused() -> None:
    """Review N1: ``timestamp()`` reads a naive time as the host's local time, which would move
    the expiry by the host's offset. It is refused, and an aware time in any zone is the same
    instant."""
    made = datetime(2027, 1, 1, 4, 30, tzinfo=UTC)
    with pytest.raises(ValueError, match="time zone"):
        stripe_plugin.checkout_expires_at(made.replace(tzinfo=None))
    lagos = made.astimezone(timezone(timedelta(hours=1)))
    assert stripe_plugin.checkout_expires_at(lagos) == stripe_plugin.checkout_expires_at(made)


async def test_stripe_a_checkout_with_a_naive_time_is_never_sent(
    stripe: fake_stripe.FakeStripe,
) -> None:
    req = request_for(STARTER_USD, created_at=datetime.now(UTC).replace(tzinfo=None))
    with pytest.raises(ValueError, match="time zone"):
        await registry.get("stripe").checkout.start(req)
    assert stripe.requests == []


def _post_form(
    stripe: fake_stripe.FakeStripe, path: str, form: dict[str, str], key: str
) -> httpx.Response:
    return stripe.handle(
        httpx.Request(
            "POST",
            f"https://api.stripe.com{path}",
            headers={
                "Authorization": f"Bearer {fake_stripe.SECRET_KEY}",
                "Idempotency-Key": key,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            content="&".join(f"{k}={v}" for k, v in form.items()).encode(),
        )
    )


def test_fake_stripe_measures_an_expiry_from_when_the_request_arrives(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """Review N2: Stripe measures "30 minutes to 24 hours after Checkout Session creation" from
    when the request arrives, not from when the fake was made. An hour after the fake was made
    (its ``now`` unchanged), an expiry 30 minutes after that ``now`` is in the past."""
    form = {
        "mode": "subscription",
        "line_items[0][price]": STARTER_USD.provider_ref,
        "line_items[0][quantity]": "1",
        "expires_at": str(stripe.now + 30 * 60),
    }
    stripe._now_set_at -= 3600  # an hour of real time since ``now`` was set
    answer = _post_form(stripe, "/v1/checkout/sessions", form, "k")
    assert answer.status_code == 400 and answer.json()["error"]["param"] == "expires_at"
    form["expires_at"] = str(stripe.now + 3600 + 30 * 60)
    assert _post_form(stripe, "/v1/checkout/sessions", form, "k").status_code == 200
    (session,) = stripe.sessions.values()
    assert session["created"] == stripe.now + 3600


def test_fake_stripe_replays_a_saved_500_under_its_key(stripe: fake_stripe.FakeStripe) -> None:
    """Review N2: "Stripe caches ``500`` responses from ``POST`` requests that use an
    idempotency key. Retrying with the same key returns the cached response" (Advanced error
    handling, read 1 Jan 2027). Another status (a 503 here) is not saved; the same key with
    other parameters is still an ``idempotency_error``; a new key runs."""
    path = "/v1/checkout/sessions/cs_test_x/expire"
    stripe.fail_with = 500
    assert _post_form(stripe, path, {}, "expire-cs_test_x").status_code == 500
    stripe.fail_with = None
    replayed = _post_form(stripe, path, {}, "expire-cs_test_x")
    assert replayed.status_code == 500 and replayed.json()["error"]["type"] == "api_error"
    other = _post_form(stripe, path, {"x": "1"}, "expire-cs_test_x")
    assert other.json()["error"]["type"] == "idempotency_error"
    stripe.fail_with = 503
    assert _post_form(stripe, path, {}, "expire-again").status_code == 503
    stripe.fail_with = None
    assert _post_form(stripe, path, {}, "expire-again").status_code == 404  # it ran: no such


async def test_fake_stripe_refuses_an_expiry_outside_30_minutes_to_24_hours(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """The fake keeps Stripe's documented range ("anywhere from 30 minutes to 24 hours after
    Checkout Session creation"), so a test cannot pass by sending an expiry Stripe refuses; the
    refusal saves nothing under the key (it failed validation)."""
    form = {
        "mode": "subscription",
        "line_items[0][price]": STARTER_USD.provider_ref,
        "line_items[0][quantity]": "1",
    }
    for seconds, status in ((30 * 60 - 1, 400), (24 * 3600 + 1, 400), (30 * 60, 200)):
        form["expires_at"] = str(stripe.now + seconds)
        answer = stripe.handle(
            httpx.Request(
                "POST",
                "https://api.stripe.com/v1/checkout/sessions",
                headers={
                    "Authorization": f"Bearer {fake_stripe.SECRET_KEY}",
                    "Idempotency-Key": "k",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                content="&".join(f"{k}={v}" for k, v in form.items()).encode(),
            )
        )
        assert answer.status_code == status, seconds
        if status == 400:
            assert answer.json()["error"]["param"] == "expires_at"
    assert len(stripe.sessions) == 1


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
    paystack: fake_paystack.FakePaystack, *, amount: int | None = None
) -> tuple[CheckoutRequest, list[dict]]:
    req = request_for(STARTER_NGN, email="payer@example.com")
    started = await registry.get("paystack").checkout.start(req)
    return req, paystack.pay(started.session_ref, amount=amount)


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
    assert await checkout.expire(started.session_ref, attempt=1) == "expired"
    sent = stripe.requests[-1]
    assert (sent.method, sent.url.path) == (
        "POST",
        f"/v1/checkout/sessions/{started.session_ref}/expire",
    )
    session = stripe.sessions[started.session_ref]
    assert (session["status"], session["url"]) == ("expired", None)
    assert await checkout.expire(started.session_ref, attempt=1) == "expired"  # already
    paid = await checkout.start(request_for(STARTER_USD))
    stripe.pay(paid.session_ref)
    assert await checkout.expire(paid.session_ref, attempt=1) == "complete"
    assert stripe.sessions[paid.session_ref]["status"] == "complete"


def _expire_path(session_ref: str) -> str:
    return f"/v1/checkout/sessions/{session_ref}/expire"


def _sent(stripe: fake_stripe.FakeStripe, since: int) -> list[tuple[str, str, str | None]]:
    """Each request since ``since``: its method, path and idempotency key."""
    return [
        (r.method, r.url.path, r.headers.get("idempotency-key")) for r in stripe.requests[since:]
    ]


async def test_stripe_an_expire_after_a_stripe_500_is_tried_again_for_real(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """STRIPE-EXPIRE-5XX. Stripe saves a 500 under its key and answers every retry with that
    key the same 500 ("Retries with the same key return the saved response, including ``500``
    errors", Idempotent requests, read 1 Jan 2027). So a retry first reads the session (the
    500's outcome is "indeterminate": "Retrieve the relevant object", Advanced error handling)
    and, still open, expires it under a key of its own attempt: attempt 3 expires a session
    attempts 1 and 2 could not. Each key comes from the attempt's number, never the clock."""
    checkout = registry.get("stripe").checkout
    sid = (await checkout.start(request_for(STARTER_USD))).session_ref
    stripe.fail_once[_expire_path(sid)] = 2
    since = len(stripe.requests)
    with pytest.raises(ValueError, match="counted from 1"):
        await checkout.expire(sid, attempt=0)  # no attempt 0: nothing sent
    for attempt in (1, 2):
        with pytest.raises(ProviderError) as caught:
            await checkout.expire(sid, attempt=attempt)
        assert (caught.value.status, caught.value.retry) == (500, True)
    assert await checkout.expire(sid, attempt=3) == "expired"
    read = ("GET", f"/v1/checkout/sessions/{sid}", None)
    assert _sent(stripe, since) == [
        ("POST", _expire_path(sid), f"expire-{sid}-1"),
        read,
        ("POST", _expire_path(sid), f"expire-{sid}-2"),
        read,
        ("POST", _expire_path(sid), f"expire-{sid}-3"),
    ]
    assert stripe.idempotency[f"expire-{sid}-1"][2] == 500  # still saved at Stripe
    assert (stripe.sessions[sid]["status"], stripe.sessions[sid]["url"]) == ("expired", None)


async def test_stripe_a_500_whose_expire_was_done_is_found_expired_and_not_sent_again(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """A 500 may come from an expire Stripe did make ("the operation might have produced side
    effects"): the retry reads the session, finds it expired and sends nothing more."""
    checkout = registry.get("stripe").checkout
    sid = (await checkout.start(request_for(STARTER_USD))).session_ref
    stripe.lose_answer[_expire_path(sid)] = 1
    with pytest.raises(ProviderError):
        await checkout.expire(sid, attempt=1)
    assert stripe.sessions[sid]["status"] == "expired"
    since = len(stripe.requests)
    assert await checkout.expire(sid, attempt=2) == "expired"
    assert _sent(stripe, since) == [("GET", f"/v1/checkout/sessions/{sid}", None)]


async def test_stripe_a_session_paid_after_a_500_stays_complete(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """The customer pays between the failed attempt and the retry: the retry reads
    ``complete`` and returns it without asking Stripe to expire anything, so a paid session is
    never touched (Stripe would refuse anyway: only an ``open`` session can be expired)."""
    checkout = registry.get("stripe").checkout
    sid = (await checkout.start(request_for(STARTER_USD))).session_ref
    stripe.fail_once[_expire_path(sid)] = 1
    with pytest.raises(ProviderError):
        await checkout.expire(sid, attempt=1)
    stripe.pay(sid)
    since = len(stripe.requests)
    assert await checkout.expire(sid, attempt=2) == "complete"
    assert _sent(stripe, since) == [("GET", f"/v1/checkout/sessions/{sid}", None)]
    assert stripe.sessions[sid]["status"] == "complete"


@pytest.mark.parametrize("status", [403, 400, 200])
async def test_stripe_an_expire_that_leaves_the_session_open_is_a_failure(
    stripe: fake_stripe.FakeStripe, status: int
) -> None:
    """Review of PR #278, N3. Stripe refuses the expire with a status not worth retrying (403:
    "The API key doesn't have permissions to perform the request", Errors, read 1 Jan 2027; 400:
    a request it will not take), or answers with the session still ``open``: it can still be
    paid, so the expire is a failure (``retry`` false: the outbox closes the task failed and
    staff are told, ``task_failed``), never a finished expire."""
    checkout = registry.get("stripe").checkout
    sid = (await checkout.start(request_for(STARTER_USD))).session_ref
    read = ("GET", f"/v1/checkout/sessions/{sid}", None)
    expire = ("POST", _expire_path(sid), f"expire-{sid}-1")
    if status == 200:

        def answered_open(request: httpx.Request) -> httpx.Response:
            if request.url.path != _expire_path(sid):
                return stripe.handle(request)
            stripe.requests.append(request)
            return httpx.Response(200, json=stripe.sessions[sid])

        http.set_transport(httpx.MockTransport(answered_open))
        sent = [expire]
    else:
        stripe.refuse[_expire_path(sid)] = status
        sent = [expire, read]
    since = len(stripe.requests)
    with pytest.raises(ProviderError, match="still open") as caught:
        await checkout.expire(sid, attempt=1)
    assert caught.value.retry is False
    assert _sent(stripe, since) == sent
    assert stripe.sessions[sid]["status"] == "open"


@pytest.mark.parametrize("attempt", [1, 2])
@pytest.mark.parametrize("change", ["another session", "live mode"])
async def test_stripe_an_expire_reading_a_session_not_ours_is_refused(
    stripe: fake_stripe.FakeStripe, change: str, attempt: int
) -> None:
    """Review of PR #278, N6. The session an expire reads first (attempt 2 on) or is answered
    with must be the one asked about, in test mode: another session's id, or a live-mode
    session, is refused, and after a read nothing more is sent."""
    checkout = registry.get("stripe").checkout
    sid = (await checkout.start(request_for(STARTER_USD))).session_ref
    if change == "another session":
        other = (await checkout.start(request_for(STARTER_USD))).session_ref
        stripe.sessions[sid]["id"] = other
    else:
        stripe.sessions[sid]["livemode"] = True
    since = len(stripe.requests)
    with pytest.raises(RefusedReadingError):
        await checkout.expire(sid, attempt=attempt)
    assert _sent(stripe, since) == [
        ("GET", f"/v1/checkout/sessions/{sid}", None)
        if attempt == 2
        else ("POST", _expire_path(sid), f"expire-{sid}-1")
    ]


def test_stripe_an_expire_key_stays_within_stripes_255_characters() -> None:
    """Review of PR #278, N2. "Idempotency keys are up to 255 characters long" (Idempotent
    requests, read 1 Jan 2027). A key that fits names the session; one that would not names the
    SHA-256 of the session's id instead: one key per id and attempt, the same each time."""
    fits = "cs_" + "a" * 243  # "expire-<id>-9" is 255 characters
    assert stripe_plugin.expire_key(fits, 9) == f"expire-{fits}-9"
    assert len(stripe_plugin.expire_key(fits, 9)) == 255
    fits_digest = hashlib.sha256(fits.encode()).hexdigest()
    assert stripe_plugin.expire_key(fits, 10) == f"expire-{fits_digest}-10"  # 256 as it was
    long = "cs_" + "b" * 297
    assert len(long) == 300
    digest = hashlib.sha256(long.encode()).hexdigest()
    made = [stripe_plugin.expire_key(long, n) for n in range(1, 9)]
    assert made == [f"expire-{digest}-{n}" for n in range(1, 9)]
    assert max(len(key) for key in made) <= 255
    assert stripe_plugin.expire_key(long[:-1] + "c", 8) != made[-1]


async def test_stripe_expires_a_session_with_the_longest_id_we_take(
    stripe: fake_stripe.FakeStripe,
) -> None:
    """The longest id ``_ref`` takes (253 characters; Stripe's are about 66 today) is expired
    with a key Stripe takes: the fake refuses a key over 255 characters, as Stripe says."""
    checkout = registry.get("stripe").checkout
    sid = (await checkout.start(request_for(STARTER_USD))).session_ref
    longest = "cs_" + "a" * 250
    assert stripe_plugin._ref(longest, "cs_") == longest
    stripe.sessions[longest] = {**stripe.sessions.pop(sid), "id": longest}
    since = len(stripe.requests)
    assert await checkout.expire(longest, attempt=1) == "expired"
    digest = hashlib.sha256(longest.encode()).hexdigest()
    assert _sent(stripe, since) == [("POST", _expire_path(longest), f"expire-{digest}-1")]


#: A planted address: fixed, so test ids are the same in every process (CI shards).
EMAIL = "leak-stripe-param@planted.example"


def _refusing(error: dict[str, object], status: int = 400) -> None:
    """Every provider request is answered ``status`` with this Stripe error object."""
    http.set_transport(httpx.MockTransport(lambda _: httpx.Response(status, json={"error": error})))


async def _refused(caplog: pytest.LogCaptureFixture) -> tuple[ProviderError, str]:
    """A Stripe POST refused: the error raised, and the log lines ``http.call`` wrote."""
    caplog.clear()
    try:
        with (
            caplog.at_level(logging.WARNING, logger=http.log.name),
            pytest.raises(ProviderError) as caught,
        ):
            await http.call(
                "stripe",
                "POST",
                "https://api.stripe.com/v1/checkout/sessions",
                secret=fake_stripe.SECRET_KEY,
                form={"expires_at": "1"},
            )
    finally:
        http.set_transport(None)
    return caught.value, "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("code", "param", "said"),
    [
        (None, "expires_at", "stripe POST answered 400 invalid_request_error param expires_at"),
        (
            "parameter_invalid_integer",
            "line_items[0][quantity]",
            "stripe POST answered 400 parameter_invalid_integer param line_items[0][quantity]",
        ),
        ("resource_missing", None, "stripe POST answered 400 resource_missing"),
    ],
)
async def test_a_refused_stripe_request_names_the_field_never_the_message(
    caplog: pytest.LogCaptureFixture, code: str | None, param: str | None, said: str
) -> None:
    """STRIPE-ERROR-PARAM. A refused request's log line and error name Stripe's ``code`` (else
    its ``type``) and ``param``, "the parameter related to the error" (Errors, read 1 Jan 2027),
    so a database clock far behind Stripe's shows as a refused ``expires_at``. Never the
    ``message``, the ``doc_url`` or any other text: each here carries a planted email."""
    _refusing(
        {
            "type": "invalid_request_error",
            "code": code,
            "param": param,
            "message": f"Invalid value for {param}: {EMAIL}",
            "doc_url": f"https://docs.stripe.com/error-codes/x?who={EMAIL}",
            "request_log_url": f"https://dashboard.stripe.com/test/logs/req_1?q={EMAIL}",
        }
    )
    error, logged = await _refused(caplog)
    assert logged == said
    assert str(error) == said.replace(" POST", "")
    assert (error.code, error.param, error.retry) == (
        code or "invalid_request_error",
        param or "",
        False,
    )
    assert EMAIL not in logged + str(error) + repr(vars(error))


@pytest.mark.parametrize(
    "param",
    [
        EMAIL,
        "Expires_At",
        "expires at",
        "expires_at\n",
        "expires-at",
        "x" * 65,
        "",
        42,
        ["expires_at"],
        "4242424242424242",  # a card number
        "07700900123",  # a phone number
        "123456",  # a one-time code
        "john.smith",  # a person's name
        "1expires_at",
        "_expires_at",
    ],
)
async def test_a_param_not_shaped_like_a_name_is_dropped(
    caplog: pytest.LogCaptureFixture, param: object
) -> None:
    """Only a name's shape (``[a-z][a-z0-9_\\[\\]]{0,63}``: a letter first, no dot) is added:
    anything else Stripe put in ``param`` is left out whole, never cut down to a shape (review
    of PR #278, N1: digits alone are a card or phone number or a code, a dotted word a name)."""
    _refusing({"type": "invalid_request_error", "param": param, "message": EMAIL})
    error, logged = await _refused(caplog)
    assert logged == "stripe POST answered 400 invalid_request_error"
    assert error.param == "" and str(error) == "stripe answered 400 invalid_request_error"


@pytest.mark.parametrize(
    "code", [EMAIL, "Resource_Missing", "x" * 65, "résumé", 7, "4242424242424242", "card.number"]
)
async def test_a_code_not_shaped_like_a_name_falls_back_to_the_type(
    caplog: pytest.LogCaptureFixture, code: object
) -> None:
    """``code`` is held to the same shape; without one the ``type`` is named, and a ``type``
    not shaped like a name is left out too."""
    _refusing({"type": "api_error", "code": code, "param": "expires_at"}, status=500)
    error, logged = await _refused(caplog)
    assert logged == "stripe POST answered 500 api_error param expires_at"
    assert (error.code, error.retry) == ("api_error", True)
    _refusing({"type": EMAIL, "code": code}, status=500)
    error, logged = await _refused(caplog)
    assert logged == "stripe POST answered 500" and error.code == ""


async def test_stripe_refusing_expires_at_names_it_in_the_log(
    stripe: fake_stripe.FakeStripe, caplog: pytest.LogCaptureFixture
) -> None:
    """The refusal the brief is about, as the fake gives it (its documented range): a checkout
    whose ``expires_at`` Stripe finds too near is logged with ``param expires_at``."""
    form = {
        "mode": "subscription",
        "line_items[0][price]": STARTER_USD.provider_ref,
        "line_items[0][quantity]": "1",
        "expires_at": str(stripe.now + 60),
    }
    with (
        caplog.at_level(logging.WARNING, logger=http.log.name),
        pytest.raises(ProviderError) as caught,
    ):
        await http.call(
            "stripe",
            "POST",
            "https://api.stripe.com/v1/checkout/sessions",
            secret=fake_stripe.SECRET_KEY,
            headers={"Idempotency-Key": "k"},
            form=form,
        )
    assert caught.value.param == "expires_at"
    assert [r.getMessage() for r in caplog.records] == [
        "stripe POST answered 400 invalid_request_error param expires_at"
    ]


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


async def test_paystack_change_never_takes_a_subscription_off_its_date_or_made_before_it(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """Review round 3, G2 and G3: the subscription a change already made is the payer's on the
    new plan, starting within a minute of the change's date and created since the change
    began. One starting two minutes off, or one made before the change began, is another
    subscription: the change makes its own."""
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(code)
    assert current.period_end is not None
    customer = paystack.subscriptions[code]["customer"]
    growth = paystack.plans[GROWTH_NGN.provider_ref]
    paystack.clock = current.as_of - timedelta(seconds=5)
    before = paystack._subscription(customer, growth, current.period_end)["subscription_code"]
    paystack.clock = None
    off = paystack._subscription(customer, growth, current.period_end + timedelta(minutes=2))
    change = await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=current.as_of)
    assert change.scheduled_ref not in (before, off["subscription_code"])
    assert len(paystack.subscriptions) == 4
    creates = [r for r in paystack.requests if r.method == "POST" and r.url.path == "/subscription"]
    assert len(creates) == 1


async def test_paystack_finds_every_subscription_a_change_made_by_its_customer(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """Review round 3, F1 and F2: what a change made is looked up by the customer (Fetch
    Customer, then List Subscriptions), with the rules the change itself reuses by: on the new
    plan, starting within a minute of the change's date (30 s off is the same date, 2 minutes
    off is not), created since the change began, oldest first. With no answer the look fails,
    so the caller never takes "none found" for "none made"."""
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(code)
    assert current.period_end is not None
    starts, since = current.period_end, current.as_of
    customer = paystack.subscriptions[code]["customer"]
    growth = paystack.plans[GROWTH_NGN.provider_ref]
    paystack.clock = since - timedelta(seconds=5)
    paystack._subscription(customer, growth, starts)  # made before the change began
    paystack.clock = since + timedelta(seconds=1)
    near = paystack._subscription(customer, growth, starts + timedelta(seconds=30))
    paystack._subscription(customer, growth, starts + timedelta(minutes=2))
    paystack._subscription(customer, paystack.plans[STARTER_NGN.provider_ref], starts)
    paystack.clock = since + timedelta(seconds=2)
    exact = paystack._subscription(customer, growth, starts - timedelta(seconds=59))
    paystack.clock = None
    found = await subs.made_by_change(current.customer_ref, GROWTH_NGN, starts, since)
    assert [r.subscription_ref for r in found] == [
        near["subscription_code"],
        exact["subscription_code"],
    ]
    assert all(r.price == GROWTH_NGN for r in found)
    fetched = [r for r in paystack.requests if r.url.path.startswith("/customer/")]
    assert [r.url.path for r in fetched] == [f"/customer/{current.customer_ref}"]
    paystack.subscriptions[near["subscription_code"]]["status"] = "non-renewing"
    again = await subs.made_by_change(current.customer_ref, GROWTH_NGN, starts, since)
    assert [r.subscription_ref for r in again] == [exact["subscription_code"]]
    paystack.fail_with = 503
    with pytest.raises(ProviderError):
        await subs.made_by_change(current.customer_ref, GROWTH_NGN, starts, since)
    paystack.fail_with = None
    with pytest.raises(RefusedReadingError):
        await subs.made_by_change("not a customer code", GROWTH_NGN, starts, since)


@pytest.mark.parametrize(("interval", "low", "high"), [("month", 27, 32), ("year", 361, 367)])
def test_paystack_a_payments_subscription_first_charges_one_period_after_it(
    interval: str, low: int, high: int
) -> None:
    """Review round 3, F3: a payment binds a subscription only if it first charges one billing
    period after the payment: 27 to 32 days for a month (the 28th rule, a day either side for
    the time of day), 361 to 367 days for a year (Paystack does not document a year; the
    monthly 28th rule applied to it, read in Lagos at midnight, is the shortest)."""
    from datetime import UTC, datetime

    from cloudoptics.billing.providers.paystack import charges_a_period_after

    paid = datetime(2027, 3, 31, 10, 0, tzinfo=UTC)
    second = timedelta(seconds=1)
    assert charges_a_period_after(interval, paid, paid + timedelta(days=low))
    assert charges_a_period_after(interval, paid, paid + timedelta(days=high))
    assert not charges_a_period_after(interval, paid, paid + timedelta(days=low) - second)
    assert not charges_a_period_after(interval, paid, paid + timedelta(days=high) + second)


def test_paystack_the_window_holds_every_documented_next_payment_2027_to_2029() -> None:
    """Review round 3, F3 (the verifier's calendar): a payment at four times of day on every
    day from 2027 to 2029, its subscription made 5 s later, the day read in UTC or in Lagos
    (UTC+1), and the next payment at the same time, at local midnight or at 07:00 UTC; for a
    year, with and without the monthly 28th rule. Every one falls inside the window."""
    from datetime import UTC, date, datetime
    from datetime import time as clock_time

    from cloudoptics.billing.providers.paystack import charges_a_period_after

    def documented_next(created: datetime, interval: str, *, annual_28th: bool) -> datetime:
        """Paystack's documented rule (subscriptions guide, read 26 Dec 2026): monthly, the
        same day; created on the 29th to 31st, the 28th. Annual is not documented: the same
        day a year later (29 Feb: 28 Feb), or, with ``annual_28th``, the 28th rule as well."""
        if interval == "year":
            day = created.day
            if (created.month == 2 and day == 29) or (annual_28th and day > 28):
                day = 28
            return created.replace(year=created.year + 1, day=day)
        month = created.month % 12 + 1
        year = created.year + (created.month == 12)
        return created.replace(year=year, month=month, day=min(created.day, 28))

    lagos = timedelta(hours=1)
    misses: list[str] = []
    day = date(2027, 1, 1)
    while day <= date(2029, 12, 31):
        for at in (
            clock_time(0, 0, 30),
            clock_time(7, 0),
            clock_time(22, 59, 30),
            clock_time(23, 30),
        ):
            paid = datetime.combine(day, at, UTC)
            made = paid + timedelta(seconds=5)
            for shift in (timedelta(0), lagos):
                local = made + shift
                for interval, rule in (("month", False), ("year", False), ("year", True)):
                    nxt_local = documented_next(local, interval, annual_28th=rule)
                    for nxt in (
                        nxt_local - shift,
                        nxt_local.replace(hour=0, minute=0, second=0) - shift,
                        nxt_local.replace(hour=7, minute=0, second=0),
                    ):
                        if not charges_a_period_after(interval, paid, nxt):
                            misses.append(f"{interval} {rule} {paid:%Y-%m-%d %H:%M} {nxt}")
        day += timedelta(days=1)
    assert misses == []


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


def _older(paystack: fake_paystack.FakePaystack, code: str, n: int) -> None:
    """``n`` earlier subscriptions of the payer of ``code``, all over (``complete``: Paystack
    keeps listing them), as a payer with many workspaces and plan changes over the years has.
    The fake lists a customer's subscriptions in the order they were made."""
    for i in range(n):
        sub = dict(paystack.subscriptions[code], status="complete", id=100000 + i)
        sub["subscription_code"] = f"SUB_older{i:05d}"
        paystack.subscriptions[sub["subscription_code"]] = sub


def _without_meta(paystack: fake_paystack.FakePaystack) -> httpx.MockTransport:
    """Paystack's answers, with List Subscriptions' ``meta`` left out."""

    def route(request: httpx.Request) -> httpx.Response:
        answer = paystack.handle(request)
        if request.method == "GET" and request.url.path == "/subscription":
            body = answer.json()
            body.pop("meta", None)
            return httpx.Response(200, json=body)
        return answer

    return httpx.MockTransport(route)


@pytest.mark.parametrize(
    ("older", "meta", "read_whole"),
    [
        (198, True, True),  # 200 in all: the fourth page is full and the last (pageCount 4)
        (199, True, False),  # 201: a fifth page, past the pages read
        (148, False, True),  # 150 and no meta: the third page is short, so the last
        (198, False, False),  # 200 and no meta: a full fourth page may not be the last
    ],
)
async def test_paystack_a_list_longer_than_the_pages_read_is_unknown_never_none(
    paystack: fake_paystack.FakePaystack, older: int, meta: bool, read_whole: bool
) -> None:
    """Review round 6, R6-b: List Subscriptions is read to ``MAX_PAGES`` pages of ``PER_PAGE``.
    Paystack documents ``meta.pageCount`` and no order (docs-v2 Subscription API, read 31 Dec
    2026). When the pages read stop before the last page, what a change made, and what a
    payment made, are unknown: the read fails and is retried, never answered "none"."""
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    subs = registry.get("paystack").subscriptions
    current = await subs.fetch(code)
    assert current.period_end is not None
    starts, since = current.period_end, current.as_of
    _older(paystack, code, older)
    customer = paystack.subscriptions[code]["customer"]
    paystack.clock = since + timedelta(seconds=1)
    made = paystack._subscription(customer, paystack.plans[GROWTH_NGN.provider_ref], starts)
    paystack.clock = None
    if not meta:
        http.set_transport(_without_meta(paystack))
    if read_whole:
        found = await subs.made_by_change(current.customer_ref, GROWTH_NGN, starts, since)
        assert [r.subscription_ref for r in found] == [made["subscription_code"]]
        return
    with pytest.raises(ProviderError) as caught:
        await subs.made_by_change(current.customer_ref, GROWTH_NGN, starts, since)
    assert caught.value.retry
    # The change's own look for one it already made reads the same list: unknown, so nothing
    # is made (a second would charge beside it) and the old plan is not enabled again (both
    # would charge); the change is tried again, and its last attempt's outcome is unknown.
    for final in (False, True):
        with pytest.raises(ProviderError) as caught:
            await subs.change(current, GROWTH_NGN, upgrade=True, key="k", since=since, final=final)
        assert caught.value.retry and caught.value.undone is None
    creates = [r for r in paystack.requests if r.method == "POST" and r.url.path == "/subscription"]
    assert creates == []
    assert paystack.subscriptions[code]["status"] == "non-renewing"
    pages = [r for r in paystack.requests if r.method == "GET" and r.url.path == "/subscription"]
    assert {r.url.params["perPage"] for r in pages} == {"50"}
    assert max(int(r.url.params["page"]) for r in pages) == 4


async def test_paystack_a_payment_whose_subscription_is_past_the_pages_read_is_unknown(
    paystack: fake_paystack.FakePaystack,
) -> None:
    """Review round 6, R6-b: a payer with 200 earlier subscriptions pays; the subscription the
    payment made is on the fifth page. The charge is not read as "no subscription yet": the
    read fails and the event is tried again, then reported (``event_failed``)."""
    paystack.subscribe_on_pay = False
    req, events = await _paid_paystack(paystack)
    reference = f"co-{req.checkout_id}"
    first = paystack.create_subscription_for(reference)["data"]["subscription_code"]
    _older(paystack, first, 200)
    paystack.subscriptions.pop(first)
    paystack.create_subscription_for(reference)
    hooks = registry.get("paystack").webhooks
    body, headers = fake_paystack.signed(events[0])
    with pytest.raises(ProviderError) as caught:
        await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert caught.value.retry and not isinstance(caught.value, RefusedReadingError)


@pytest.mark.parametrize("data", [None, {}, "none"])
async def test_paystack_a_list_answer_that_is_no_list_is_unknown(
    paystack: fake_paystack.FakePaystack, data: object
) -> None:
    """Review round 6, R6-b: List Subscriptions answering ``status: true`` with ``data`` that is
    not a list (the Subscription API documents an array) is no answer, never "none": the
    payment's read fails and its event is tried again."""
    _, events = await _paid_paystack(paystack)

    def route(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/subscription":
            body = {"status": True, "message": "Subscriptions retrieved", "data": data}
            return httpx.Response(200, json=body)
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    hooks = registry.get("paystack").webhooks
    body, headers = fake_paystack.signed(events[0])
    with pytest.raises(ProviderError) as caught:
        await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert caught.value.retry and not isinstance(caught.value, RefusedReadingError)


@pytest.mark.parametrize(("status", "named"), [("non-renewing", True), ("complete", False)])
async def test_paystack_names_a_payments_subscription_with_whether_it_charges_again(
    paystack: fake_paystack.FakePaystack, status: str, named: bool
) -> None:
    """Review round 6, R6-c: a ``non-renewing`` subscription ("currently active, but we won't
    be charging it on the next payment date", docs-v2 Subscriptions, read 31 Dec 2026) is still
    named for a payment, marked as ending (``cancel_at_period_end``), so the service can tell:
    it never binds one to a payment, and a deleted workspace's late payment still names its
    own. One that is over is never named."""
    _, events = await _paid_paystack(paystack)
    code = events[1]["data"]["subscription_code"]
    paystack.subscriptions[code]["status"] = status
    hooks = registry.get("paystack").webhooks
    body, headers = fake_paystack.signed(events[0])
    reading = await hooks.read(hooks.verify(lower(headers), body, int(time.time())))
    assert reading.checkout is not None and reading.checkout.status == "paid"
    named_as = [(c.subscription_ref, c.cancel_at_period_end) for c in reading.candidates]
    assert named_as == ([(code, True)] if named else [])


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
