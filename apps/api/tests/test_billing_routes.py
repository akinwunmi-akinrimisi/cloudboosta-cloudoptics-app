"""Plans and billing end to end (PRD v2 4a exit gate: "Paid sign-up works end to end in both
payment methods"), in the providers' test modes through fakes that copy their documented
shapes, plus the security cases (ADR-032 section 8): the flag off, a non-admin, bad, missing,
expired and replayed signatures, duplicate and out-of-order events, a tampered amount or plan,
another workspace's webhook, the published-address check, and the plan limits."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_data_deletion import account_id, connection, member, workspace

from cloudoptics.billing import catalogue, jobs, service
from cloudoptics.billing.providers import http
from cloudoptics.platform.settings import get_settings

from . import fake_paystack, fake_stripe

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture(autouse=True)
def _empty_inbox(owner_sql: Any) -> None:
    """The webhook inbox and the task outbox are shared by every workspace, and the sweep reads
    every workspace's checkouts: each test starts with both empty and no other test's checkout
    left open, due, still to be looked at for strays, or lapsed with a reference Verify
    Transaction would be asked about (``service.lapsed_unpaid``: within the 72 hours its
    payment may still bind, or before them for a new subscription; each test's provider fakes
    know only its own)."""
    owner_sql("DELETE FROM billing_event")
    owner_sql("DELETE FROM billing_task")
    owner_sql(
        "UPDATE billing_checkout SET status = 'expired' WHERE status IN ('starting', 'open') "
        "OR (kind = 'change' AND status = 'scheduled')"
    )
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '73 hours' "
        "WHERE kind = 'checkout' AND status = 'expired' "
        "AND coalesce(expires_at, created_at + interval '30 minutes') "
        "> now() - interval '73 hours'"
    )
    owner_sql(
        "UPDATE billing_checkout SET session_ref = NULL WHERE kind = 'checkout' "
        "AND status = 'expired' AND subscription_ref IS NULL AND session_ref IS NOT NULL"
    )
    owner_sql("UPDATE billing_checkout SET checked_at = 'infinity' WHERE kind = 'change'")


@pytest.fixture
def fakes() -> Iterator[tuple[fake_stripe.FakeStripe, fake_paystack.FakePaystack]]:
    stripe, paystack = fake_stripe.FakeStripe(), fake_paystack.FakePaystack()

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    yield stripe, paystack
    http.set_transport(None)


@pytest.fixture
def billing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: tuple[fake_stripe.FakeStripe, fake_paystack.FakePaystack],
) -> tuple[fake_stripe.FakeStripe, fake_paystack.FakePaystack]:
    s = get_settings()
    monkeypatch.setattr(s, "billing_enabled", True)
    monkeypatch.setattr(s, "billing_catalogue_json", "")
    monkeypatch.setattr(s, "billing_webhook_check_ip", False)
    monkeypatch.setattr(s, "billing_design_partners", "")
    monkeypatch.setattr(s, "billing_design_partner_until", "")
    monkeypatch.setattr(s, "billing_stripe_secret_key", SecretStr(fake_stripe.SECRET_KEY))
    monkeypatch.setattr(s, "billing_stripe_webhook_secret", SecretStr(fake_stripe.WEBHOOK_SECRET))
    monkeypatch.setattr(s, "billing_paystack_secret_key", SecretStr(fake_paystack.SECRET_KEY))
    monkeypatch.setattr(
        s, "billing_paystack_webhook_secret", SecretStr(fake_paystack.SIGNING_SECRET)
    )
    return fakes


def base(tenant: str) -> str:
    return f"/v1/tenants/{tenant}/billing"


async def hook(
    client: AsyncClient, provider: str, event: dict[str, Any], **sign: Any
) -> httpx.Response:
    signer = fake_stripe.signed if provider == "stripe" else fake_paystack.signed
    body, headers = signer(event, **sign)
    return await client.post(f"/v1/billing/webhooks/{provider}", content=body, headers=headers)


async def summary(client: AsyncClient, tenant: str, headers: dict, **params: str) -> dict:
    r = await client.get(base(tenant), headers=headers, params=params)
    assert r.status_code == 200, r.text
    return dict(r.json())


async def checkout(
    client: AsyncClient,
    tenant: str,
    headers: dict,
    plan: str = "starter",
    currency: str = "USD",
    interval: str = "month",
) -> dict:
    r = await client.post(
        f"{base(tenant)}/checkout",
        json={"plan": plan, "currency": currency, "interval": interval},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


async def paid_stripe(
    client: AsyncClient, stripe: fake_stripe.FakeStripe, tenant: str, headers: dict
) -> list[dict]:
    started = await checkout(client, tenant, headers)
    session_id = started["url"].split("/pay/")[1].split("#")[0]
    events = stripe.pay(session_id)
    for event in events:
        assert (await hook(client, "stripe", event)).status_code == 200
    return events


async def paid_paystack(
    client: AsyncClient, paystack: fake_paystack.FakePaystack, tenant: str, headers: dict
) -> list[dict]:
    started = await checkout(client, tenant, headers, currency="NGN")
    events = paystack.pay(f"co-{started['checkoutId']}")
    for event in events:
        assert (await hook(client, "paystack", event)).status_code == 200
    return events


def event_rows(owner_sql: Any) -> list[tuple[Any, ...]]:
    return owner_sql("SELECT provider, status, outcome, attempts FROM billing_event")


def audit_actions(owner_sql: Any, tenant: str) -> list[str]:
    rows = owner_sql(
        "SELECT action FROM audit_log WHERE tenant_id = %s AND action LIKE 'billing.%%' "
        "ORDER BY id",
        tenant,
    )
    return [r[0] for r in rows]


# --- The flag and the role -------------------------------------------------------------------


async def test_flag_off_every_route_is_404_and_nothing_is_called(
    client: AsyncClient, login: Any, fakes: Any
) -> None:
    stripe, paystack = fakes
    tenant, headers = await workspace(client, login, "Off Ltd")
    calls = [
        ("GET", base(tenant), None),
        ("GET", f"{base(tenant)}/invoices", None),
        ("POST", f"{base(tenant)}/checkout", {"plan": "starter", "currency": "USD"}),
        ("POST", f"{base(tenant)}/change", {"plan": "growth"}),
        ("POST", f"{base(tenant)}/cancel", None),
        ("POST", f"{base(tenant)}/resume", None),
        ("POST", f"{base(tenant)}/checkout/{uuid.uuid4()}/refresh", None),
    ]
    for method, url, body in calls:
        # To the admin it does not exist; without a sign-in it is refused first, as every
        # workspace route is (test_connect_invites, test_support_access check the whole API).
        r = await client.request(method, url, json=body, headers=headers)
        assert r.status_code == 404, (method, url, r.status_code)
        r = await client.request(method, url, json=body)
        assert r.status_code == 401, (method, url, r.status_code)
    for provider in ("stripe", "paystack"):
        r = await hook(client, provider, {"id": "evt_1", "object": "event", "type": "x"})
        assert r.status_code == 404
    assert stripe.requests == [] and paystack.requests == []
    # The workspace says billing is off, so the web shows no billing page.
    r = await client.get(f"/v1/tenants/{tenant}", headers=headers)
    assert r.status_code == 200 and r.json()["billing"] is False
    # And the Free limit does not apply either: billing off, nothing changes.
    await connection(client, tenant, headers, account_id())
    await connection(client, tenant, headers, account_id())


@pytest.mark.parametrize("role", ["member", "viewer"])
async def test_only_admins_see_or_change_billing(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any, role: str
) -> None:
    stripe, paystack = billing
    tenant, _ = await workspace(client, login, "Roles Ltd")
    other = await member(client, login, owner_sql, tenant, role)
    for method, path, body in [
        ("GET", "", None),
        ("GET", "/invoices", None),
        ("POST", "/checkout", {"plan": "starter", "currency": "USD"}),
        ("POST", "/change", {"plan": "growth"}),
        ("POST", "/cancel", None),
        ("POST", "/resume", None),
    ]:
        r = await client.request(method, base(tenant) + path, json=body, headers=other)
        assert r.status_code == 403, (path, r.text)
    assert stripe.requests == [] and paystack.requests == []
    assert owner_sql("SELECT count(*) FROM billing_checkout WHERE tenant_id = %s", tenant) == [(0,)]


# --- The exit gate: paid sign-up in both payment methods -------------------------------------


async def test_paid_sign_up_end_to_end_with_stripe(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Stripe Ltd")
    before = await summary(client, tenant, headers, currency="GBP")
    assert (before["plan"], before["status"], before["effectivePlan"]) == ("free", "free", "free")
    assert before["limits"] == {"cloudAccounts": 1, "cloudAccountsUsed": 0}
    assert before["placeholderPrices"] is True
    starter = next(p for p in before["plans"] if p["plan"] == "starter")
    assert {"amount": "1.00", "currency": "GBP", "interval": "month", "partner": False} in starter[
        "prices"
    ]

    started = await checkout(client, tenant, headers, currency="USD")
    assert started["url"].startswith("https://checkout.stripe.com/")
    pending = await summary(client, tenant, headers)
    assert pending["checkoutOpen"] is True and pending["plan"] == "free"

    session_id = started["url"].split("/pay/")[1].split("#")[0]
    for event in stripe.pay(session_id):
        r = await hook(client, "stripe", event)
        assert (r.status_code, r.json()) == (200, {"received": True})

    after = await summary(client, tenant, headers)
    assert (after["plan"], after["status"], after["effectivePlan"]) == (
        "starter",
        "active",
        "starter",
    )
    assert (after["provider"], after["currency"], after["interval"]) == ("stripe", "USD", "month")
    assert after["limits"]["cloudAccounts"] is None and after["checkoutOpen"] is False
    invoices = (await client.get(f"{base(tenant)}/invoices", headers=headers)).json()
    assert [(i["status"], i["amountPaid"], i["currency"]) for i in invoices] == [
        ("paid", "1.00", "USD")
    ]
    assert "billing.checkout_started" in audit_actions(owner_sql, tenant)
    assert "billing.plan_changed" in audit_actions(owner_sql, tenant)
    # Stripe generates the subscription and invoice events before the checkout's: they came
    # before the workspace was known, and the sweep processes them again.
    assert ("pending", "unknown") in [r[1:3] for r in event_rows(owner_sql)]
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}
    # No personal data from the provider is kept.
    stored = json.dumps(owner_sql("SELECT * FROM billing_invoice"), default=str)
    assert "jenny" not in stored.lower() and "invoice.stripe.com" not in stored

    ids: dict[str, str] = {}
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, value in (
        ("billing.summary.json", after),
        ("billing.free.json", before),
        ("billing.invoices.json", invoices),
        ("billing.checkout.json", started),
    ):
        (WEB_FIXTURES / name).write_text(
            json.dumps(stable(_dates(value), ids), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _dates(value: Any) -> Any:
    """Fixed values for what changes per run (times, the hosted page's address)."""
    raw = json.dumps(value)
    for key in ("periodEnd", "periodStart", "issuedAt"):
        raw = _replace_values(raw, key, "2027-01-25T09:00:00Z")
    raw = _replace_values(raw, "url", "https://checkout.stripe.com/c/pay/cs_test_example")
    raw = _replace_values(raw, "ref", "in_example")
    raw = _replace_values(raw, "number", "ABCD-0001")
    return json.loads(raw)


def _replace_values(raw: str, key: str, value: str) -> str:
    def fix(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: (value if k == key and obj[k] else fix(v)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [fix(v) for v in obj]
        return obj

    return json.dumps(fix(json.loads(raw)))


async def test_paid_sign_up_end_to_end_with_paystack(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Naira Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    assert started["url"].startswith("https://checkout.paystack.com/")
    sent = json.loads(paystack.requests[-1].content)
    assert (sent["amount"], sent["currency"]) == ("100000", "NGN")  # kobo, from the catalogue
    me = (await client.get("/v1/me", headers=headers)).json()
    assert sent["email"] == me["email"]  # Paystack needs the payer's email

    for event in paystack.pay(f"co-{started['checkoutId']}"):
        assert (await hook(client, "paystack", event)).status_code == 200

    after = await summary(client, tenant, headers)
    assert (after["plan"], after["status"], after["provider"], after["currency"]) == (
        "starter",
        "active",
        "paystack",
        "NGN",
    )
    invoices = (await client.get(f"{base(tenant)}/invoices", headers=headers)).json()
    assert [(i["status"], i["amountPaid"], i["currency"]) for i in invoices] == [
        ("paid", "1000.00", "NGN")
    ]
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}


async def test_naira_annual_price_is_locked_for_twelve_months(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Annual Ltd")
    started = await checkout(client, tenant, headers, currency="NGN", interval="year")
    for event in paystack.pay(f"co-{started['checkoutId']}"):
        await hook(client, "paystack", event)
    after = await summary(client, tenant, headers)
    locked = datetime.fromisoformat(after["nairaPriceLockedUntil"])
    assert timedelta(days=364) < locked - datetime.now(UTC) < timedelta(days=367)


# --- Duplicates, order and replays -----------------------------------------------------------


async def test_events_duplicated_and_out_of_order_end_in_the_same_state(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Order Ltd")
    started = await checkout(client, tenant, headers)
    events = stripe.pay(started["url"].split("/pay/")[1].split("#")[0])
    for event in [*reversed(events), *events]:
        assert (await hook(client, "stripe", event)).status_code == 200
    # The subscription and invoice events came before the workspace was known: retried.
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    after = await summary(client, tenant, headers)
    assert (after["plan"], after["status"]) == ("starter", "active")
    assert len(event_rows(owner_sql)) == 3  # each event stored once
    assert audit_actions(owner_sql, tenant).count("billing.plan_changed") == 1
    invoices = (await client.get(f"{base(tenant)}/invoices", headers=headers)).json()
    assert len(invoices) == 1


async def test_paystack_subscription_event_before_the_charge_is_retried(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Early Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    charge, created = paystack.pay(f"co-{started['checkoutId']}")
    await hook(client, "paystack", created)
    assert [r[1:3] for r in event_rows(owner_sql)] == [("pending", "unknown")]
    await hook(client, "paystack", charge)
    assert (await summary(client, tenant, headers))["plan"] == "starter"
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}


async def test_a_replayed_webhook_is_processed_once(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Replay Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    reads_before = len(stripe.requests)
    body, sig = fake_stripe.signed(events[-1])
    for _ in range(3):
        r = await client.post("/v1/billing/webhooks/stripe", content=body, headers=sig)
        assert r.status_code == 200
    assert len(stripe.requests) == reads_before  # duplicates are not read again
    assert len(event_rows(owner_sql)) == 3


async def test_an_old_signed_webhook_is_refused(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    old = int(time.time()) - 600
    r = await hook(client, "stripe", {"id": "evt_old", "object": "event", "type": "x"}, t=old)
    assert r.status_code == 400
    r = await hook(client, "paystack", {"event": "charge.success", "data": {}}, t=old)
    assert r.status_code == 401
    assert event_rows(owner_sql) == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Stripe-Signature": "t=1,v1=" + "0" * 64},
        {"Stripe-Signature": "garbage"},
        {"Paystack-Signature": "t=1,v1=whk_1:" + "0" * 128},
        {"x-paystack-signature": "0" * 128},
    ],
)
async def test_bad_or_missing_signatures_are_refused_and_nothing_is_stored(
    client: AsyncClient, owner_sql: Any, billing: Any, headers: dict[str, str]
) -> None:
    stripe, paystack = billing
    body = json.dumps({"id": "evt_1", "object": "event", "type": "invoice.paid"}).encode()
    r = await client.post("/v1/billing/webhooks/stripe", content=body, headers=headers)
    assert r.status_code == 400
    r = await client.post("/v1/billing/webhooks/paystack", content=body, headers=headers)
    assert r.status_code == 401
    assert event_rows(owner_sql) == [] and stripe.requests == [] and paystack.requests == []


async def test_a_signature_with_the_wrong_secret_is_refused(
    client: AsyncClient, owner_sql: Any, billing: Any
) -> None:
    event = {"id": "evt_1", "object": "event", "type": "invoice.paid"}
    wrong = "whsec_" + "wrong"  # a made-up secret the server does not hold
    assert (await hook(client, "stripe", event, secret=wrong)).status_code == 400
    ps = {"event": "charge.success", "data": {"reference": "x"}}
    assert (await hook(client, "paystack", ps, secret=wrong)).status_code == 401
    assert event_rows(owner_sql) == []


@pytest.mark.parametrize("signing_secret", [False, True])
async def test_a_paystack_webhook_signed_as_paystacks_sample_is_checked_with_the_secret_key(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
    signing_secret: bool,
) -> None:
    """Review round 6: Paystack's webhook page (docs-v2, read 31 Dec 2026) signs every event with
    the secret key: its sample computes ``crypto.createHmac('sha512', secret).update(JSON.
    stringify(req.body)).digest('hex')`` and compares it with ``x-paystack-signature``. It gives
    no secret, body or signature to check against, so the sample's computation is repeated here
    on a compact JSON body (what ``JSON.stringify`` writes). With no signing secret configured
    (it is optional) the webhook is accepted and applied; with one, only ``Paystack-Signature``
    is, so a webhook carrying only the secret-key header is refused (no downgrade)."""
    _stripe, paystack = billing
    if not signing_secret:
        monkeypatch.setattr(get_settings(), "billing_paystack_webhook_secret", SecretStr(""))
    tenant, headers = await workspace(client, login, f"Sample Signed {signing_secret} Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    charge, created = paystack.pay(f"co-{started['checkoutId']}")
    codes = []
    for event in (charge, created):
        body = json.dumps(event, separators=(",", ":")).encode()
        digest = hmac.new(fake_paystack.SECRET_KEY.encode(), body, hashlib.sha512).hexdigest()
        r = await client.post(
            "/v1/billing/webhooks/paystack",
            content=body,
            headers={"x-paystack-signature": digest, "Content-Type": "application/json"},
        )
        codes.append(r.status_code)
    if signing_secret:
        assert codes == [401, 401] and event_rows(owner_sql) == []
        return
    assert codes == [200, 200]
    summary_now = await summary(client, tenant, headers)
    assert summary_now["plan"] == "starter"


async def test_a_paystack_webhook_logs_which_header_accepted_or_refused_it_by_name_only(
    client: AsyncClient,
    owner_sql: Any,
    billing: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Review round 7: the owner sets the optional signing secret only after a test-mode
    webhook signed with it is accepted on staging (ADR-032 owner action 3). The check is the
    route's log: accepted names the event type and the header that passed; refused names the
    reason. Neither carries a secret, a signature or the body."""
    event = {"event": "charge.success", "data": {"reference": "x"}}
    with caplog.at_level(logging.INFO, logger="cloudoptics.billing"):
        assert (await hook(client, "paystack", event)).status_code == 200
        wrong = "whsec_" + "wrong"  # a made-up secret the server does not hold
        assert (await hook(client, "paystack", event, secret=wrong)).status_code == 401
    said = [r.getMessage() for r in caplog.records if r.name.startswith("cloudoptics.billing")]
    assert "billing: paystack webhook accepted (charge.success, paystack-signature)" in said
    assert "billing: paystack webhook refused: no signature matches" in said
    held = (fake_paystack.SIGNING_SECRET, fake_paystack.SECRET_KEY, wrong, '"reference"')
    assert not [m for m in said if any(h in m for h in held)]


async def test_webhooks_only_from_the_published_addresses(
    client: AsyncClient, owner_sql: Any, billing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "billing_webhook_check_ip", True)
    event = {"id": "evt_1", "object": "event", "type": "invoice.paid"}
    assert (await hook(client, "stripe", event)).status_code == 403
    assert (await hook(client, "paystack", {"event": "x", "data": {}})).status_code == 403
    assert event_rows(owner_sql) == []


async def test_a_body_too_large_is_refused(client: AsyncClient, billing: Any) -> None:
    body = b"{" + b" " * (300 * 1024) + b"}"
    r = await client.post("/v1/billing/webhooks/stripe", content=body)
    assert r.status_code == 413


async def test_a_body_without_a_length_is_read_only_up_to_the_cap(
    client: AsyncClient, billing: Any
) -> None:
    # Sent in chunks with no Content-Length: the server stops reading once past 256 KB rather
    # than holding the whole body in memory first.
    sent = 0

    async def chunks() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(64):  # 4 MB in all
            sent += 1
            yield b" " * (64 * 1024)

    r = await client.post("/v1/billing/webhooks/stripe", content=chunks())
    assert r.status_code == 413
    assert sent <= 6, sent


async def test_events_we_do_not_read_are_stored_as_ignored_without_a_call(
    client: AsyncClient, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    event = stripe.event("payment_intent.created", {"id": "pi_1", "object": "payment_intent"})
    assert (await hook(client, "stripe", event)).status_code == 200
    assert [r[1:3] for r in event_rows(owner_sql)] == [("ignored", "not_billing")]
    assert stripe.requests == []


# --- Tampering -------------------------------------------------------------------------------


async def test_a_short_paystack_payment_does_not_buy_the_plan(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Short Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    charge, created = paystack.pay(f"co-{started['checkoutId']}", amount=5000)
    # The body claims the full amount; Paystack's Verify says 50 naira.
    charge["data"]["amount"] = 100000
    await hook(client, "paystack", charge)
    await hook(client, "paystack", created)
    after = await summary(client, tenant, headers)
    assert (after["plan"], after["effectivePlan"]) == ("free", "free")
    assert "billing.amount_mismatch" in audit_actions(owner_sql, tenant)
    assert owner_sql("SELECT status FROM billing_checkout WHERE tenant_id = %s", tenant) == [
        ("refused",)
    ]


async def test_a_webhook_body_naming_a_bigger_plan_changes_nothing(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Body Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    forged = json.loads(json.dumps(events[0]))
    forged["id"] = events[0]["id"]  # Stripe's own event: the body was edited
    item = forged["data"]["object"]["items"]["data"][0]
    scale = catalogue.load().price("scale", "USD", "month")
    assert scale is not None
    item["price"]["id"], item["price"]["unit_amount"] = scale.provider_ref, 1
    stripe.events[forged["id"] + "x"] = forged  # not needed by the server: it reads by id
    body = json.dumps(forged).encode()
    _, sig = fake_stripe.signed({}, body=body)
    # A new body under the same event id is a duplicate (stored once); under a new id, Stripe
    # has no such event.
    assert (
        await client.post("/v1/billing/webhooks/stripe", content=body, headers=sig)
    ).status_code == 200
    forged["id"] = "evt_forged"
    body = json.dumps(forged).encode()
    _, sig = fake_stripe.signed({}, body=body)
    await client.post("/v1/billing/webhooks/stripe", content=body, headers=sig)
    after = await summary(client, tenant, headers)
    assert (after["plan"], after["effectivePlan"]) == ("starter", "starter")


async def test_a_subscription_at_another_price_than_the_checkout_is_not_taken(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Swap Ltd")
    started = await checkout(client, tenant, headers)
    session_id = started["url"].split("/pay/")[1].split("#")[0]
    growth = catalogue.load().price("growth", "USD", "month")
    assert growth is not None
    stripe.sessions[session_id]["_price"] = growth.provider_ref  # paid at another price
    stripe.sessions[session_id]["amount_total"] = 100  # and the amount still matches
    for event in stripe.pay(session_id):
        await hook(client, "stripe", event)
    after = await summary(client, tenant, headers)
    assert after["plan"] == "free"


@pytest.mark.parametrize(
    ("field", "value"),
    # The amount, or (found by mutation testing) the currency: either one not the price chosen.
    [("amount_total", 1), ("currency", "gbp")],
)
async def test_a_checkout_amount_other_than_the_catalogue_price_is_refused(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any, field: str, value: object
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Amount Ltd")
    started = await checkout(client, tenant, headers)
    session_id = started["url"].split("/pay/")[1].split("#")[0]
    stripe.sessions[session_id][field] = value
    for event in stripe.pay(session_id):
        await hook(client, "stripe", event)
    assert (await summary(client, tenant, headers))["plan"] == "free"
    assert "billing.amount_mismatch" in audit_actions(owner_sql, tenant)


async def test_the_client_cannot_name_an_amount(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Client Ltd")
    # The workspace says billing is on (the web shows the page to admins).
    assert (await client.get(f"/v1/tenants/{tenant}", headers=headers)).json()["billing"] is True
    # A field the API does not take is refused, not ignored (ASVS 5.0 2.2.1): no provider call.
    for extra in ({"amount": "0.01"}, {"price": "price_x"}, {"amountMinor": 1}):
        r = await client.post(
            f"{base(tenant)}/checkout",
            json={"plan": "starter", "currency": "USD", **extra},
            headers=headers,
        )
        assert r.status_code == 422, (extra, r.text)
    r = await client.post(
        f"{base(tenant)}/change", json={"plan": "growth", "amount": "0.01"}, headers=headers
    )
    assert r.status_code == 422
    assert stripe.requests == []
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "starter", "currency": "USD"}, headers=headers
    )
    assert r.status_code == 201
    form = stripe.requests[-1].content.decode()
    starter = catalogue.load().price("starter", "USD", "month")
    assert starter is not None and starter.provider_ref in form and "price_x" not in form
    for plan in ("free", "enterprise"):
        r = await client.post(
            f"{base(tenant)}/checkout", json={"plan": plan, "currency": "USD"}, headers=headers
        )
        assert r.status_code == 422
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "starter", "currency": "EUR"}, headers=headers
    )
    assert r.status_code == 422


# --- Another workspace -----------------------------------------------------------------------


async def test_a_webhook_for_another_workspace_changes_only_that_workspace(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    a, a_headers = await workspace(client, login, "A Ltd")
    b, b_headers = await workspace(client, login, "B Ltd")
    b_started = await checkout(client, b, b_headers)
    await paid_stripe(client, stripe, a, a_headers)
    assert (await summary(client, a, a_headers))["plan"] == "starter"
    assert (await summary(client, b, b_headers))["plan"] == "free"
    # B cannot read A's checkout, nor refresh it into B.
    a_checkout = owner_sql("SELECT id FROM billing_checkout WHERE tenant_id = %s", a)[0][0]
    r = await client.post(f"{base(b)}/checkout/{a_checkout}/refresh", headers=b_headers)
    assert r.status_code == 404
    # A reading of A's subscription applied for B is refused.
    sub = owner_sql("SELECT subscription_ref FROM billing_account WHERE tenant_id = %s", a)[0][0]
    from cloudoptics.billing.providers import registry
    from cloudoptics.platform.db import get_sessionmaker, scope

    reading = await registry.get("stripe").webhooks.read(_sub_event(stripe, sub))
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(b))
        applied = await service.apply_reading(session, "stripe", reading, tenant_id=uuid.UUID(b))
    assert applied.outcome == "other_workspace"
    assert (await summary(client, b, b_headers))["plan"] == "free"
    assert b_started["checkoutId"]


def _sub_event(stripe: fake_stripe.FakeStripe, sub: str) -> Any:
    from cloudoptics.billing.providers.base import WebhookEvent

    event = stripe.event("customer.subscription.updated", stripe.subscriptions[sub])
    return WebhookEvent("stripe", event["id"], event["type"], event["id"])


# --- Plan limits, bands and design partners --------------------------------------------------


async def test_free_includes_one_cloud_account(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Limit Ltd")
    await connection(client, tenant, headers, account_id())
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account_id()}, headers=headers
    )
    assert (r.status_code, r.json().get("code")) == (403, "plan_limit"), r.text
    r = await client.post(f"/v1/tenants/{tenant}/connections/intents", headers=headers)
    assert r.status_code == 403
    await paid_stripe(client, stripe, tenant, headers)
    await connection(client, tenant, headers, account_id())  # Starter: no limit


async def test_design_partners_have_every_feature_without_paying(
    client: AsyncClient, login: Any, billing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, headers = await workspace(client, login, "Partner Ltd")
    monkeypatch.setattr(get_settings(), "billing_design_partners", tenant)
    await connection(client, tenant, headers, account_id())
    await connection(client, tenant, headers, account_id())
    view = await summary(client, tenant, headers, currency="USD")
    assert (view["designPartner"], view["effectivePlan"]) == (True, "scale")
    starter = next(p for p in view["plans"] if p["plan"] == "starter")
    assert {"amount": "0.50", "currency": "USD", "interval": "month", "partner": True} in starter[
        "prices"
    ]
    yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
    monkeypatch.setattr(get_settings(), "billing_design_partner_until", yesterday)
    assert (await summary(client, tenant, headers))["effectivePlan"] == "free"


def _spend(owner_sql: Any, tenant: str, conn: str, account: str, usd: int) -> None:
    today = datetime.now(UTC).date().replace(day=1)
    for back in (1, 2, 3):
        month = (today - timedelta(days=28 * back)).replace(day=2)
        owner_sql(
            "INSERT INTO cost_daily (tenant_id, connection_id, usage_date, billing_period, "
            "provider_account_id, service_code, service_name, service_category, "
            "charge_category, tag_set_hash, billed_cost_usd, effective_cost_usd, net_cost_usd, "
            "data_version) VALUES (%s, %s, %s, %s, %s, 'AmazonEC2', 'EC2', 'Compute', 'Usage', "
            "'\\x00', %s, %s, %s, 'v1')",
            tenant,
            conn,
            month,
            month.replace(day=1),
            account,
            usd,
            usd,
            usd,
        )


async def test_over_the_band_shows_a_notice_and_never_cuts_mid_month(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    tenant, headers = await workspace(client, login, "Band Ltd")
    account = account_id()
    conn = await connection(client, tenant, headers, account)
    owner_sql("INSERT INTO tag_set (tenant_id, hash, tags) VALUES (%s, '\\x00', '{}')", tenant)
    _spend(owner_sql, tenant, conn, account, 12000)
    view = await summary(client, tenant, headers)
    band = view["band"]
    assert (band["averageUsd"], band["months"], band["plan"], band["over"]) == (
        "12000.00",
        3,
        "growth",
        True,
    )
    first_of_next = (datetime.now(UTC).date().replace(day=28) + timedelta(days=4)).replace(day=1)
    assert band["appliesFrom"] == first_of_next.isoformat()
    unavailable = {p["plan"]: p["unavailable"] for p in view["plans"]}
    assert unavailable["starter"] == "below_band" and unavailable["growth"] is None
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "starter", "currency": "USD"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "below_band")
    assert view["effectivePlan"] == "free"  # nothing taken away


# --- Changes, cancel and resume --------------------------------------------------------------


async def test_stripe_upgrade_now_and_downgrade_at_the_period_end(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Change Ltd")
    await paid_stripe(client, stripe, tenant, headers)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert (r.json()["plan"], r.json()["effectivePlan"]) == ("growth", "growth")
    r = await client.post(f"{base(tenant)}/change", json={"plan": "starter"}, headers=headers)
    view = r.json()
    assert (view["plan"], view["effectivePlan"], view["keptPlan"]) == (
        "starter",
        "growth",
        "growth",
    )
    r = await client.post(f"{base(tenant)}/change", json={"plan": "starter"}, headers=headers)
    assert r.json()["code"] == "same_plan"
    actions = audit_actions(owner_sql, tenant)
    assert actions.count("billing.plan_change_requested") == 2


async def test_paystack_change_starts_at_the_next_payment_date(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Later Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["scheduledChange"]["plan"] == "growth"
    assert view["scheduledChange"]["startsAt"] == view["periodEnd"]
    assert (view["plan"], view["cancelAtPeriodEnd"]) == ("starter", True)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "scale"}, headers=headers)
    assert r.json()["code"] in ("change_scheduled", "canceling")
    r = await client.post(f"{base(tenant)}/resume", headers=headers)
    assert r.json()["code"] == "change_scheduled"


async def test_cancel_keeps_the_plan_to_the_period_end_and_resume_keeps_it(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Cancel Ltd")
    await paid_stripe(client, stripe, tenant, headers)
    view = (await client.post(f"{base(tenant)}/cancel", headers=headers)).json()
    assert (view["status"], view["cancelAtPeriodEnd"], view["effectivePlan"]) == (
        "active",
        True,
        "starter",
    )
    view = (await client.post(f"{base(tenant)}/resume", headers=headers)).json()
    assert view["cancelAtPeriodEnd"] is False
    assert "billing.cancel_requested" in audit_actions(owner_sql, tenant)


async def test_checkout_refusals(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Refuse Ltd")
    first = await checkout(client, tenant, headers)
    again = await checkout(client, tenant, headers)
    assert again == first  # the same open checkout, not a second one
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "growth", "currency": "USD"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "checkout_open")
    # The checkout lapses when Stripe's session expires (review S5: one expiry, Stripe's).
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    paid = await paid_stripe(client, stripe, tenant, headers)
    assert paid
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "growth", "currency": "USD"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "already_subscribed")


async def test_the_provider_down_charges_nothing_and_frees_the_checkout(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Down Ltd")
    stripe.fail_with = 503
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "starter", "currency": "USD"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (502, "payment_provider_unavailable")
    assert owner_sql("SELECT status FROM billing_checkout WHERE tenant_id = %s", tenant) == [
        ("failed",)
    ]
    stripe.fail_with = None
    await checkout(client, tenant, headers)


def _posted_keys(stripe: fake_stripe.FakeStripe) -> list[str]:
    return [r.headers["idempotency-key"] for r in stripe.requests if r.method == "POST"]


def _checkout_rows(owner_sql: Any, tenant: str) -> list[tuple[Any, ...]]:
    return owner_sql(
        "SELECT id, status FROM billing_checkout WHERE tenant_id = %s ORDER BY created_at",
        tenant,
    )


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name.startswith("cloudoptics")]


async def test_a_checkout_too_late_for_its_expiry_is_replaced_by_a_new_one(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """STRIPE-IDEM: the checkout reaches Stripe two minutes after its record was created (a slow
    request, on the clock the record's age is kept on). The expiry its record fixes is then under
    Stripe's 30 minutes, so it is not sent: it is closed as failed, a warning names it and how
    late it was (ids and numbers only, review S1), and one new checkout, with a new id and so a
    new idempotency key, is started and sent in its place; its audit row says which one it
    replaces (review N4). The old checkout's key never reaches Stripe."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Late Ltd")
    fake_stripe.our_monotonic(monkeypatch, 0, 120, 0)  # read, late send; read, send
    with caplog.at_level(logging.INFO, logger="cloudoptics"):
        started = await checkout(client, tenant, headers)
    rows = _checkout_rows(owner_sql, tenant)
    assert [status for _, status in rows] == ["failed", "open"]
    (late, _), (fresh, _) = rows
    assert started["checkoutId"] == str(fresh)
    assert late != fresh and _posted_keys(stripe) == [f"checkout-{fresh}"]
    (session,) = stripe.sessions.values()
    assert session["client_reference_id"] == str(fresh)
    details = owner_sql(
        "SELECT target_id, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'billing.checkout_started' ORDER BY id",
        tenant,
    )
    assert [(target, "replaces" in after) for target, after in details] == [
        (str(late), False),
        (str(fresh), True),
    ]
    assert details[1][1]["replaces"] == str(late)
    (warning,) = [line for line in _lines(caplog) if "not sent" in line]
    assert warning.startswith(f"billing: checkout {late} not sent, 9")  # 90 s and a little
    assert "Late Ltd" not in warning and "@" not in warning
    assert await checkout(client, tenant, headers) == started  # a second click: the same one


async def test_a_checkout_too_late_twice_answers_unavailable_and_frees_the_workspace(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only one new checkout is started: if it is too late as well, the answer is the provider
    unavailable, as for any failure, both checkouts are closed, nothing reached Stripe, and the
    next click starts afresh."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Later Ltd")
    clock = fake_stripe.our_monotonic(monkeypatch, 0, 120, 0, 120)
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "starter", "currency": "USD"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (502, "payment_provider_unavailable")
    statuses = owner_sql("SELECT status FROM billing_checkout WHERE tenant_id = %s", tenant)
    assert statuses == [("failed",), ("failed",)]
    assert _posted_keys(stripe) == []
    clock[:] = [0.0]
    await checkout(client, tenant, headers)
    assert len(_posted_keys(stripe)) == 1


def _our_host_clock(monkeypatch: pytest.MonkeyPatch, ahead: int) -> None:
    """Our host's wall clock ``ahead`` seconds ahead of the database's (and Stripe's): the
    routes' and the Stripe plug-in's ``datetime.now``."""
    from cloudoptics.billing import routes

    class Ahead(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return datetime.now(tz) + timedelta(seconds=ahead)

    monkeypatch.setattr(routes, "datetime", Ahead)
    fake_stripe.our_clock(monkeypatch, datetime.now(UTC) + timedelta(seconds=ahead))


@pytest.mark.parametrize("ahead", [30, 45, 60])
async def test_the_database_clock_behind_ours_does_not_fail_checkout(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ahead: int,
) -> None:
    """Review S1 (probe P2): the record is stamped by the database's clock and its age is
    measured on it, so a database clock 30-60 seconds behind our host's changes nothing: the
    checkout is sent at once, no record is failed, nothing is logged as late. (Measured against
    our clock, every click was too late twice: 502, two failed records, no log line.)"""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Skew Ltd")
    _our_host_clock(monkeypatch, ahead)
    with caplog.at_level(logging.INFO, logger="cloudoptics"):
        started = await checkout(client, tenant, headers)
    assert [status for _, status in _checkout_rows(owner_sql, tenant)] == ["open"]
    assert _posted_keys(stripe) == [f"checkout-{started['checkoutId']}"]
    assert not [line for line in _lines(caplog) if "not sent" in line]


async def test_a_refused_replacement_leaves_the_late_checkout_closed(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review S2 (probe P3): the first send is too late and the new checkout's checks then
    refuse (here a deletion scheduled in between: 409). The late checkout's close was committed
    before the new one started, so it is ``failed``, not left ``starting`` to hold the
    workspace for 30 minutes: the next click starts a checkout."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Block Ltd")
    clock = fake_stripe.our_monotonic(monkeypatch, 0, 120, 0)
    real = service.deletion_scheduled
    calls: list[int] = []

    async def second_refused(session: Any, tenant_id: Any) -> bool:
        calls.append(1)
        return len(calls) == 2

    monkeypatch.setattr(service, "deletion_scheduled", second_refused)
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "starter", "currency": "USD"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "deletion_scheduled")
    assert [status for _, status in _checkout_rows(owner_sql, tenant)] == ["failed"]
    assert _posted_keys(stripe) == []
    monkeypatch.setattr(service, "deletion_scheduled", real)
    clock[:] = [0.0]
    started = await checkout(client, tenant, headers)
    assert _posted_keys(stripe) == [f"checkout-{started['checkoutId']}"]


async def test_slow_queued_calls_run_after_the_send_and_cannot_make_it_late(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review N6 (probe P1): the queued calls (inline, each a Stripe call) take a minute here,
    on the clock the record's age is kept on. They run after the send, so the first record is
    sent and stays the only one; run before it, the checkout would be too late."""
    from cloudoptics.billing import outbox

    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Kick Ltd")
    clock = fake_stripe.our_monotonic(monkeypatch, 0.0)
    real_kick = outbox.kick

    async def slow_kick(task_ids: list[Any]) -> None:
        clock[:] = [60.0]
        await real_kick(task_ids)

    monkeypatch.setattr(outbox, "kick", slow_kick)
    started = await checkout(client, tenant, headers)
    assert [status for _, status in _checkout_rows(owner_sql, tenant)] == ["open"]
    assert _posted_keys(stripe) == [f"checkout-{started['checkoutId']}"]


async def test_time_spent_in_the_transaction_counts_in_the_age(
    client: AsyncClient, login: Any, billing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 1, R1-N1 (probe P7): the record's age is read as ``clock_timestamp() -
    created_at``, so database time spent in the transaction before the read (lock waits, the
    audit lock; here a 0.1 s ``pg_sleep``, which "will be at least as long as specified") is in
    it. With ``now()``, the transaction's start, which ``created_at`` is, the age would always
    be 0."""
    tenant, headers = await workspace(client, login, "Slow Txn Ltd")
    real_get, real_age = service.get_checkout, service.checkout_age
    ages: list[float] = []

    async def slow_get(session: Any, checkout_id: Any) -> Any:
        await session.execute(text("SELECT pg_sleep(0.1)"))
        return await real_get(session, checkout_id)

    async def seen_age(session: Any, checkout_id: Any) -> float:
        ages.append(await real_age(session, checkout_id))
        return ages[-1]

    monkeypatch.setattr(service, "get_checkout", slow_get)
    monkeypatch.setattr(service, "checkout_age", seen_age)
    await checkout(client, tenant, headers)
    assert len(ages) == 1 and ages[0] >= 0.1


async def test_the_session_expiry_is_the_records_own_time(
    client: AsyncClient, login: Any, owner_sql: Any, billing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review N6 (probe P6): the session's ``expires_at`` is the database record's
    ``created_at`` (to the second) plus 31 minutes, whatever our host's clock says (10 s ahead
    here)."""
    from cloudoptics.billing import routes

    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Own Time Ltd")

    class Ahead(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return datetime.now(tz) + timedelta(seconds=10)

    monkeypatch.setattr(routes, "datetime", Ahead)
    started = await checkout(client, tenant, headers)
    ((created,),) = owner_sql(
        "SELECT floor(extract(epoch FROM created_at))::bigint FROM billing_checkout WHERE id = %s",
        started["checkoutId"],
    )
    (session,) = stripe.sessions.values()
    assert session["expires_at"] == int(created) + 31 * 60


async def test_a_failure_of_the_queued_calls_never_fails_a_sent_checkout(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Review N3, jobs inline: the checkout is sent, then the queued call (expiring a lapsed
    checkout's session at Stripe) raises. The answer is still the new checkout, its record is
    open, the call's row stays pending for the 5-minute sweep, and the log line names the
    error's class only, never its text."""
    from cloudoptics.billing import outbox

    assert get_settings().jobs_mode == "inline"
    tenant, headers = await workspace(client, login, "Kick Fails Ltd")
    lapsed = await checkout(client, tenant, headers)
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE id = %s",
        lapsed["checkoutId"],
    )

    async def broken(task_id: Any, now: Any) -> str:
        raise RuntimeError("private words")

    monkeypatch.setattr(outbox, "run_task", broken)
    with caplog.at_level(logging.INFO, logger="cloudoptics"):
        started = await checkout(client, tenant, headers, plan="growth")
    assert started["checkoutId"] != lapsed["checkoutId"]
    rows = owner_sql(
        "SELECT id::text, status, session_ref IS NOT NULL FROM billing_checkout "
        "WHERE tenant_id = %s ORDER BY created_at",
        tenant,
    )
    assert rows == [(lapsed["checkoutId"], "expired", True), (started["checkoutId"], "open", True)]
    assert owner_sql("SELECT kind, status FROM billing_task") == [("expire_checkout", "pending")]
    (line,) = [line for line in _lines(caplog) if "queued calls" in line]
    assert (
        line
        == f"billing: queued calls not run after checkout {started['checkoutId']} (RuntimeError)"
    )
    assert not [line for line in _lines(caplog) if "private words" in line]


async def test_a_workspace_with_a_paid_plan_cannot_be_scheduled_for_deletion(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Keep Ltd")
    await paid_stripe(client, stripe, tenant, headers)
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Keep Ltd"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "paid_plan_active")
    await client.post(f"{base(tenant)}/cancel", headers=headers)
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Keep Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "growth", "currency": "USD"}, headers=headers
    )
    assert r.status_code == 409


async def test_refresh_after_the_hosted_page_reads_the_checkout_now(
    client: AsyncClient, login: Any, billing: Any
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Back Ltd")
    started = await checkout(client, tenant, headers)
    stripe.pay(started["url"].split("/pay/")[1].split("#")[0])  # no webhook arrives
    r = await client.post(
        f"{base(tenant)}/checkout/{started['checkoutId']}/refresh", headers=headers
    )
    assert r.status_code == 200 and r.json()["plan"] == "starter"
