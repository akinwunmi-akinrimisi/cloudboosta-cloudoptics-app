"""Billing over a subscription's whole life (PR #228 review round 1, ADR-032 sections 4 to 6):
who a payment belongs to when one payer pays for two workspaces (B1), what happens to a plan
when its workspace is deleted (B2), a Paystack plan change at its start date (S3) and while it
is being made (S4), checkouts that lapse, late and duplicate payments (S5), cancel and resume
back and forth (S6), the price of a change shown before it is made (S7), and the smaller
review points (past due, a read that writes nothing, the published addresses as a setting).

Everything runs against the fakes, which copy the providers' documented shapes; jobs run
inline, so a task queued after a commit has run by the time a request answers."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from httpx import AsyncClient
from test_costmap_group_routes import WEB_FIXTURES
from test_data_deletion import Outbox, outbox, workspace  # noqa: F401 - fixture

from cloudoptics.billing import catalogue, jobs
from cloudoptics.billing import outbox as billing_outbox
from cloudoptics.billing.providers import http
from cloudoptics.platform.settings import get_settings
from cloudoptics.privacy import jobs as deletion_jobs

from . import fake_paystack, fake_stripe
from .test_billing_routes import (  # noqa: F401 - fixtures
    _empty_inbox,
    audit_actions,
    base,
    billing,
    checkout,
    event_rows,
    fakes,
    hook,
    paid_paystack,
    paid_stripe,
    summary,
)

pytestmark = pytest.mark.usefixtures("database")

STAFF = "billing-staff@cloudoptics.test"


@pytest.fixture(autouse=True)
def _empty_outbox(owner_sql: Any) -> None:
    """The task outbox and the tombstones are shared by every workspace."""
    owner_sql("DELETE FROM billing_task")
    owner_sql("DELETE FROM billing_tombstone")


@pytest.fixture
def staff(monkeypatch: pytest.MonkeyPatch, outbox: Outbox) -> Outbox:  # noqa: F811
    """Staff alerts go to ``platform_admin_emails``; the mailer is swapped for a list."""
    monkeypatch.setattr(get_settings(), "platform_admin_emails", STAFF)
    return outbox


def tasks(owner_sql: Any) -> list[tuple[Any, ...]]:
    return owner_sql(
        "SELECT kind, provider, ref, reason, status FROM billing_task ORDER BY created_at, kind"
    )


def alerts(box: Outbox) -> list[str]:
    return [e.subject for e in box.sent if e.tag == "billing_alert"]


def account(owner_sql: Any, tenant: str) -> tuple[Any, ...]:
    rows = owner_sql(
        "SELECT plan, status, subscription_ref, cancel_at_period_end FROM billing_account "
        "WHERE tenant_id = %s",
        tenant,
    )
    return rows[0] if rows else ()


async def second_workspace(client: AsyncClient, headers: dict, name: str) -> str:
    """Another workspace with the same admin (the same email, so one Paystack customer)."""
    r = await client.post("/v1/tenants", json={"name": name, "countryCode": "NG"}, headers=headers)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def session_of(started: dict) -> str:
    return str(started["url"].split("/pay/")[1].split("#")[0])


async def deliver(client: AsyncClient, provider: str, events: list[dict]) -> list[int]:
    return [(await hook(client, provider, event)).status_code for event in events]


# --- B1: one payer, two workspaces -----------------------------------------------------------


async def test_one_payer_two_workspaces_each_get_their_own_paystack_plan(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review B1 (reviewer RV1). Paystack keeps one customer per email, so an admin paying for
    two workspaces is one customer with two subscriptions. Each workspace gets the one its own
    payment created; a renewal or a cancel of one never touches the other."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Agency A")
    b = await second_workspace(client, headers, "Agency B")
    await paid_paystack(client, paystack, a, headers)
    started = await checkout(client, b, headers, currency="NGN")
    assert await deliver(client, "paystack", paystack.pay(f"co-{started['checkoutId']}")) == [
        200,
        200,
    ]
    assert len(paystack.customers) == 1  # one payer
    sub_a, sub_b = (account(owner_sql, t)[2] for t in (a, b))
    assert sub_a and sub_b and sub_a != sub_b
    assert {sub_a, sub_b} == set(paystack.subscriptions)
    for tenant in (a, b):
        view = await summary(client, tenant, headers)
        assert (view["plan"], view["status"], view["effectivePlan"]) == (
            "starter",
            "active",
            "starter",
        )
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}

    # A's renewal is A's invoice only.
    await hook(client, "paystack", paystack.event("invoice.update", sub_a))
    invoices_a = (await client.get(f"{base(a)}/invoices", headers=headers)).json()
    invoices_b = (await client.get(f"{base(b)}/invoices", headers=headers)).json()
    assert len(invoices_a) == len(invoices_b) + 1
    # B's cancel ends B's subscription only.
    view = (await client.post(f"{base(b)}/cancel", headers=headers)).json()
    assert view["cancelAtPeriodEnd"] is True
    assert paystack.subscriptions[sub_b]["status"] == "non-renewing"
    assert paystack.subscriptions[sub_a]["status"] == "active"
    assert (await summary(client, a, headers))["cancelAtPeriodEnd"] is False


async def test_a_paystack_payment_binds_only_a_subscription_its_payment_created(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review B1: the subscription a payment binds was created after that payment, on the
    checkout's plan. The payer's older subscription (another workspace's, not read yet) and a
    newer one on another plan are never taken; the payment waits for its own."""
    _, paystack = billing
    paystack.subscribe_on_pay = False
    clock = datetime.now(UTC).replace(microsecond=0)
    a, headers = await workspace(client, login, "Older Ltd")
    b = await second_workspace(client, headers, "Newer Ltd")
    c = await second_workspace(client, headers, "Other Plan Ltd")
    first = await checkout(client, a, headers, currency="NGN")
    paystack.clock = clock
    charge_a = paystack.pay(f"co-{first['checkoutId']}")[0]
    created_a = paystack.create_subscription_for(f"co-{first['checkoutId']}")
    paystack.clock = clock + timedelta(seconds=5)
    second = await checkout(client, b, headers, currency="NGN")
    charge_b = paystack.pay(f"co-{second['checkoutId']}")[0]
    # B's payment first: A's subscription is older than it, so B waits for its own.
    assert await deliver(client, "paystack", [charge_b]) == [200]
    assert account(owner_sql, b)[:2] == ("free", "free")
    assert ("paystack", "pending", "awaiting_subscription", 1) in event_rows(owner_sql)
    # A subscription on another plan, created after B paid (C's growth checkout).
    third = await checkout(client, c, headers, plan="growth", currency="NGN")
    paystack.clock = clock + timedelta(seconds=9)
    charge_c = paystack.pay(f"co-{third['checkoutId']}")[0]
    created_c = paystack.create_subscription_for(f"co-{third['checkoutId']}")
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert account(owner_sql, b)[:2] == ("free", "free")  # still waiting: neither is B's
    paystack.clock = clock + timedelta(seconds=12)
    created_b = paystack.create_subscription_for(f"co-{second['checkoutId']}")
    await deliver(client, "paystack", [created_b, charge_a, created_a, charge_c, created_c])
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=10))
    assert account(owner_sql, a)[2] == created_a["data"]["subscription_code"]
    assert account(owner_sql, b)[2] == created_b["data"]["subscription_code"]
    assert account(owner_sql, c)[:3] == ("growth", "active", created_c["data"]["subscription_code"])
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}


async def test_a_subscription_another_workspace_holds_is_never_bound_again(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review B1: Paystack creates a subscription some time after its charge, so A's can appear
    after B has paid, on the same plan. It is then B's oldest candidate, but A holds it: B binds
    the next one, the subscription B's own payment created."""
    _, paystack = billing
    paystack.subscribe_on_pay = False
    clock = datetime.now(UTC).replace(microsecond=0)
    a, headers = await workspace(client, login, "First Payer Ltd")
    b = await second_workspace(client, headers, "Second Payer Ltd")
    first = await checkout(client, a, headers, currency="NGN")
    second = await checkout(client, b, headers, currency="NGN")
    paystack.clock = clock
    charge_a = paystack.pay(f"co-{first['checkoutId']}")[0]
    paystack.clock = clock + timedelta(seconds=2)
    charge_b = paystack.pay(f"co-{second['checkoutId']}")[0]
    paystack.clock = clock + timedelta(seconds=4)
    created_a = paystack.create_subscription_for(f"co-{first['checkoutId']}")
    assert await deliver(client, "paystack", [charge_a, created_a]) == [200, 200]
    sub_a = created_a["data"]["subscription_code"]
    assert account(owner_sql, a)[2] == sub_a
    paystack.clock = clock + timedelta(seconds=6)
    created_b = paystack.create_subscription_for(f"co-{second['checkoutId']}")
    assert await deliver(client, "paystack", [charge_b, created_b]) == [200, 200]
    assert account(owner_sql, a)[2] == sub_a
    sub_b = created_b["data"]["subscription_code"]
    assert account(owner_sql, b)[:3] == ("starter", "active", sub_b)
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}


async def test_a_paystack_payment_binds_only_a_subscription_charging_its_own_card(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review round 2, 4(a): one payer pays two workspaces' checkouts on the same plan with
    two cards. Paystack creates A's subscription after B has paid, so it is B's only candidate
    by time and plan; it charges A's card, so B's payment waits for its own."""
    _, paystack = billing
    paystack.subscribe_on_pay = False
    clock = datetime.now(UTC).replace(microsecond=0)
    a, headers = await workspace(client, login, "Card One Ltd")
    b = await second_workspace(client, headers, "Card Two Ltd")
    first = await checkout(client, a, headers, currency="NGN")
    second = await checkout(client, b, headers, currency="NGN")
    paystack.clock = clock
    charge_a = paystack.pay(f"co-{first['checkoutId']}", card="AUTH_cardone001")[0]
    paystack.clock = clock + timedelta(seconds=2)
    charge_b = paystack.pay(f"co-{second['checkoutId']}", card="AUTH_cardtwo002")[0]
    paystack.clock = clock + timedelta(seconds=4)
    created_a = paystack.create_subscription_for(f"co-{first['checkoutId']}")
    assert await deliver(client, "paystack", [charge_b]) == [200]
    assert account(owner_sql, b)[:2] == ("free", "free")
    assert ("paystack", "pending", "awaiting_subscription", 1) in event_rows(owner_sql)
    paystack.clock = clock + timedelta(seconds=6)
    created_b = paystack.create_subscription_for(f"co-{second['checkoutId']}")
    await deliver(client, "paystack", [created_b, charge_a, created_a])
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert account(owner_sql, a)[:3] == (
        "starter",
        "active",
        created_a["data"]["subscription_code"],
    )
    assert account(owner_sql, b)[:3] == (
        "starter",
        "active",
        created_b["data"]["subscription_code"],
    )
    assert {r[1] for r in event_rows(owner_sql)} == {"done"}


@pytest.mark.parametrize("days", [10, 60])
async def test_a_paystack_payment_binds_no_subscription_made_with_a_start_date(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    days: int,
) -> None:
    """Review round 2, 4(a): a subscription of the payer's on the same plan and card, created
    after the payment, that first charges on a start date it was made with (as a plan change
    makes one) and not one billing period after the payment, was not made by that payment.
    Paystack bills a monthly plan on the day of the month it was created (the 28th for the
    29th to the 31st): 28 to 31 days later, a day's margin either side."""
    _, paystack = billing
    paystack.subscribe_on_pay = False
    clock = datetime.now(UTC).replace(microsecond=0)
    tenant, headers = await workspace(client, login, "Start Date Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    reference = f"co-{started['checkoutId']}"
    paystack.clock = clock
    charge = paystack.pay(reference)[0]
    paystack.clock = clock + timedelta(seconds=2)
    tx = paystack.transactions[reference]
    other = paystack._subscription(tx["customer"], tx["plan_object"], clock + timedelta(days=days))[
        "subscription_code"
    ]
    assert await deliver(client, "paystack", [charge]) == [200]
    assert account(owner_sql, tenant)[:2] == ("free", "free")
    paystack.clock = clock + timedelta(seconds=4)
    created = paystack.create_subscription_for(reference)
    await deliver(client, "paystack", [created])
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    mine = created["data"]["subscription_code"]
    assert account(owner_sql, tenant)[:3] == ("starter", "active", mine)
    assert paystack.subscriptions[other]["status"] == "active"  # not ours: left alone


# --- B2: a workspace deleted with a plan -----------------------------------------------------


async def test_resume_and_change_are_refused_while_the_workspace_is_being_deleted(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review B2 (reviewer RV2): once deletion is scheduled, a plan set to end cannot be kept
    or changed, so nothing charges after the workspace is gone."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Leaving Ltd")
    await paid_stripe(client, stripe, tenant, headers)
    await client.post(f"{base(tenant)}/cancel", headers=headers)
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Leaving Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    calls = len(stripe.requests)
    for path, body in (("resume", None), ("change", {"plan": "growth"})):
        r = await client.post(f"{base(tenant)}/{path}", json=body, headers=headers)
        assert (r.status_code, r.json()["code"]) == (409, "deletion_scheduled"), path
    r = await client.post(
        f"{base(tenant)}/change/preview", json={"plan": "growth"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "deletion_scheduled")
    assert len(stripe.requests) == calls
    assert next(iter(stripe.subscriptions.values()))["cancel_at_period_end"] is True


async def _delete_now(owner_sql: Any, tenant: str) -> str:
    deletion = owner_sql(
        "SELECT id FROM data_deletion WHERE tenant_id = %s AND kind = 'tenant'", tenant
    )[0][0]
    owner_sql(
        "UPDATE data_deletion SET scheduled_for = now() - interval '1 minute' WHERE id = %s",
        deletion,
    )
    outcome = await deletion_jobs.execute(
        uuid.UUID(tenant), uuid.UUID(str(deletion)), datetime.now(UTC)
    )
    assert outcome == "completed"
    assert owner_sql("SELECT count(*) FROM billing_account WHERE tenant_id = %s", tenant) == [(0,)]
    return str(deletion)


async def test_with_billing_off_deletion_is_allowed_and_the_plan_ends_once_billing_is_on(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review B2. With billing off, deleting a workspace is not blocked by a plan (the 409 would
    send the admin to a page that answers 404), and no provider is called. The deletion job
    queues the end of the subscription (an outbox row) before the billing rows are erased and
    keeps a tombstone of the provider references; once billing is on, the subscription is
    cancelled at Stripe."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Off Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    sub = events[0]["data"]["object"]["id"]
    monkeypatch.setattr(get_settings(), "billing_enabled", False)
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Off Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    calls = len(stripe.requests)
    deletion = await _delete_now(owner_sql, tenant)
    assert len(stripe.requests) == calls  # billing off: nothing called
    assert tasks(owner_sql) == [("end_subscription", "stripe", sub, "workspace_deleted", "pending")]
    kept = owner_sql("SELECT provider, kind, ref, deletion_id::text FROM billing_tombstone")
    assert ("stripe", "subscription", sub, deletion) in kept
    assert all(row[1] in ("subscription", "checkout", "session") for row in kept)

    monkeypatch.setattr(get_settings(), "billing_enabled", True)
    await jobs.sweep_once(datetime.now(UTC))
    assert stripe.subscriptions[sub]["status"] == "canceled"
    deleted = [r for r in stripe.requests if r.method == "DELETE"]
    assert [r.url.path for r in deleted] == [f"/v1/subscriptions/{sub}"]
    assert "idempotency-key" not in deleted[0].headers  # Stripe: no key on DELETE
    assert tasks(owner_sql)[0][-1] == "done"


async def test_deleting_a_workspace_ends_a_paystack_plan_and_its_scheduled_change(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review B2: a scheduled Paystack change is a second subscription that would start charging
    at its start date; deleting the workspace ends it too."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Switching Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200 and r.json()["scheduledChange"]["plan"] == "growth", r.text
    old = account(owner_sql, tenant)[2]
    new = next(code for code in paystack.subscriptions if code != old)
    assert paystack.subscriptions[new]["status"] == "active"
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Switching Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    await _delete_now(owner_sql, tenant)
    assert paystack.subscriptions[new]["status"] == "non-renewing"
    assert paystack.subscriptions[old]["status"] == "non-renewing"
    ended = {(t[2], t[4]) for t in tasks(owner_sql) if t[0] == "end_subscription"}
    assert ended == {(old, "done"), (new, "done")}


async def test_a_payment_for_a_deleted_workspace_is_ended_and_staff_are_told(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review B2: a Paystack checkout never expires, so it can be paid after its workspace is
    deleted. The tombstone recognises it: the subscription it created is ended and staff are
    told (references only, no personal data)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Gone Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Gone Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    await _delete_now(owner_sql, tenant)
    events = paystack.pay(f"co-{started['checkoutId']}")
    assert await deliver(client, "paystack", events) == [200, 200]
    sub = events[1]["data"]["subscription_code"]
    assert paystack.subscriptions[sub]["status"] == "non-renewing"
    assert ("end_subscription", "paystack", sub, "deleted_workspace", "done") in tasks(owner_sql)
    assert alerts(staff) == ["Cloudoptics billing: a payment for a deleted workspace"]
    text = staff.sent[-1].text
    me = (await client.get("/v1/me", headers=headers)).json()
    assert sub in text and me["email"] not in text and staff.sent[-1].to == [STAFF]
    assert {r[2] for r in event_rows(owner_sql)} == {"deleted_workspace"}


async def test_a_payment_for_a_deleted_workspace_never_ends_another_workspaces_plan(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review round 2, 4(a): a deleted workspace's checkout (Starter) is paid; the same payer
    pays another workspace's Growth checkout just after, and Paystack creates that one's
    subscription first. The deleted workspace's payment ends only a subscription on the plan
    it paid for: the Growth one is the other workspace's and keeps charging."""
    _, paystack = billing
    paystack.subscribe_on_pay = False
    clock = datetime.now(UTC).replace(microsecond=0)
    gone, headers = await workspace(client, login, "Gone Soon Ltd")
    kept = await second_workspace(client, headers, "Kept Ltd")
    started = await checkout(client, gone, headers, currency="NGN")
    r = await client.post(
        f"/v1/tenants/{gone}/deletion", json={"confirmName": "Gone Soon Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    await _delete_now(owner_sql, gone)
    growth = await checkout(client, kept, headers, plan="growth", currency="NGN")
    paystack.clock = clock
    charge_gone = paystack.pay(f"co-{started['checkoutId']}")[0]
    paystack.clock = clock + timedelta(seconds=2)
    charge_kept = paystack.pay(f"co-{growth['checkoutId']}")[0]
    paystack.clock = clock + timedelta(seconds=4)
    created_kept = paystack.create_subscription_for(f"co-{growth['checkoutId']}")
    kept_sub = created_kept["data"]["subscription_code"]
    assert await deliver(client, "paystack", [charge_gone]) == [200]
    assert paystack.subscriptions[kept_sub]["status"] == "active"
    assert alerts(staff) == []  # waiting for its own subscription
    paystack.clock = clock + timedelta(seconds=6)
    created_gone = paystack.create_subscription_for(f"co-{started['checkoutId']}")
    gone_sub = created_gone["data"]["subscription_code"]
    await deliver(client, "paystack", [charge_kept, created_kept, created_gone])
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert paystack.subscriptions[gone_sub]["status"] == "non-renewing"
    assert paystack.subscriptions[kept_sub]["status"] == "active"
    assert account(owner_sql, kept)[:3] == ("growth", "active", kept_sub)
    assert alerts(staff) == ["Cloudoptics billing: a payment for a deleted workspace"]


# --- S3 and S4: Paystack plan changes --------------------------------------------------------


def _start_date_passes(owner_sql: Any, paystack: Any, tenant: str, old: str, new: str) -> None:
    """The change's start date arrives: the old subscription has run out, the new one is
    charged."""
    past = fake_paystack.iso(datetime.now(UTC) - timedelta(minutes=1))
    owner_sql(
        "UPDATE billing_account SET period_end = now() - interval '1 minute' WHERE tenant_id = %s",
        tenant,
    )
    owner_sql(
        "UPDATE billing_checkout SET starts_at = now() - interval '1 minute' "
        "WHERE tenant_id = %s AND kind = 'change'",
        tenant,
    )
    paystack.subscriptions[old].update(status="cancelled", next_payment_date=past)
    paystack.subscriptions[new]["next_payment_date"] = fake_paystack.iso(
        datetime.now(UTC) + timedelta(days=30)
    )


@pytest.mark.parametrize("new_first", [True, False])
async def test_a_paystack_change_applies_at_its_start_whichever_event_comes_first(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    new_first: bool,
) -> None:
    """Review S3 (reviewer RV4): at the start date Paystack sends the new subscription's
    ``invoice.update`` and the old one's ``subscription.disable``, in no promised order. Either
    way the workspace ends on the new plan, never on Free while the new plan charges."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Switch Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    old = account(owner_sql, tenant)[2]
    new = next(code for code in paystack.subscriptions if code != old)
    _start_date_passes(owner_sql, paystack, tenant, old, new)
    events = [paystack.event("invoice.update", new), paystack.event("subscription.disable", old)]
    await deliver(client, "paystack", events if new_first else events[::-1])
    view = await summary(client, tenant, headers)
    assert (view["plan"], view["effectivePlan"], view["status"]) == ("growth", "growth", "active")
    assert view["scheduledChange"] is None
    assert account(owner_sql, tenant)[2] == new


async def test_the_sweep_applies_a_due_paystack_change_when_no_event_comes(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S3: a change whose start date has passed is read and applied by the sweep, so a
    missed event cannot leave the workspace on Free while the new plan charges."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Quiet Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    old = account(owner_sql, tenant)[2]
    new = next(code for code in paystack.subscriptions if code != old)
    _start_date_passes(owner_sql, paystack, tenant, old, new)
    assert (await summary(client, tenant, headers))["effectivePlan"] == "free"  # not yet read
    await jobs.sweep_once(datetime.now(UTC))
    view = await summary(client, tenant, headers)
    assert (view["plan"], view["effectivePlan"]) == ("growth", "growth")
    assert account(owner_sql, tenant)[2] == new


async def test_a_paystack_change_is_retried_without_a_second_subscription(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S4: the change runs as an outbox task. Paystack does not answer the first time:
    the task stays pending (the old plan disabled, so the two never both charge) and a second
    change is refused meanwhile. The retry creates the new subscription, its answer is lost,
    and it is found and taken rather than created twice."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Retry Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["changePending"] is True and r.json()["scheduledChange"] is None
    assert tasks(owner_sql) == [("change_plan", "paystack", old, "plan_change", "pending")]
    r = await client.post(f"{base(tenant)}/change", json={"plan": "scale"}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (409, "change_pending")
    assert paystack.subscriptions[old]["status"] == "non-renewing"
    paystack.lose_answer["/subscription"] = 1
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    view = await summary(client, tenant, headers)
    assert view["scheduledChange"]["plan"] == "growth" and view["changePending"] is False
    assert view["cancelAtPeriodEnd"] is True  # the old plan runs to its end
    assert len(paystack.subscriptions) == 2  # the old one and one new one
    assert tasks(owner_sql)[0][-1] == "done"


async def test_a_paystack_change_that_cannot_be_made_is_undone(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review S4: the old subscription is disabled first (founder decision D6, open), so the
    customer is never charged twice. If the new one cannot be created, the old one is enabled
    again and the workspace keeps its plan; if even that fails, staff are told."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Undo Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.refuse["/subscription"] = 400
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    view = r.json()
    assert (view["scheduledChange"], view["changePending"], view["cancelAtPeriodEnd"]) == (
        None,
        False,
        False,
    )
    assert paystack.subscriptions[old]["status"] == "active"
    posts = [r.url.path for r in paystack.requests if r.method == "POST"][-3:]
    assert posts == ["/subscription/disable", "/subscription", "/subscription/enable"]
    assert "billing.plan_change_failed" in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []
    assert change_tasks(owner_sql) == [("failed", "change_undone")]

    # The new one cannot be created and the old one cannot be enabled again: staff are told.
    paystack.refuse["/subscription/enable"] = 400
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert paystack.subscriptions[old]["status"] == "non-renewing"
    assert alerts(staff) == ["Cloudoptics billing: a plan change could not be undone"]
    assert r.json()["cancelAtPeriodEnd"] is True  # what Paystack holds now
    assert sorted(change_tasks(owner_sql)) == [
        ("failed", "change_not_undone"),
        ("failed", "change_undone"),
    ]


def change_tasks(owner_sql: Any) -> list[tuple[Any, ...]]:
    return owner_sql("SELECT status, outcome FROM billing_task WHERE kind = 'change_plan'")


def charging(paystack: Any, old: str) -> list[str]:
    """The payer's new subscriptions that will still charge (not the old one)."""
    return [
        code
        for code, sub in paystack.subscriptions.items()
        if code != old and sub["status"] in ("active", "attention")
    ]


async def test_an_outage_after_the_disable_tells_staff_on_the_last_attempt(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review round 2, R2 (the verifier's scenario): attempt 1 disables the old subscription
    and the create gets no answer; then Paystack is down for every later attempt, the last one
    included. Whether the create was made is unknown (round 3, F1: the last attempt's look for
    it gets no answer either), so staff are told to check both subscriptions, not to enable
    the old one (``change_unknown``), and the task's outcome says so."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Outage Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert paystack.subscriptions[old]["status"] == "non-renewing"
    assert alerts(staff) == []
    paystack.fail_with = 503
    start = datetime.now(UTC)
    for k in range(1, 15):
        await jobs.sweep_once(start + timedelta(minutes=6 * k))
    paystack.fail_with = None
    assert paystack.subscriptions[old]["status"] == "non-renewing"  # the plan will end
    assert charging(paystack, old) == []  # and no new one was made
    assert alerts(staff) == ["Cloudoptics billing: a plan change's outcome is not known"]
    assert change_tasks(owner_sql) == [("failed", "change_unknown")]
    guard = owner_sql(
        "SELECT status FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    )
    assert guard == [("failed",)]


async def test_a_change_run_past_its_lease_leaves_one_new_subscription(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review round 2, R1 (the verifier's scenario): attempt 1 cannot disable (no answer), so
    the task waits. Attempt 2 is held at Paystack's create; a runner during its lease cannot
    take the task (mutant N19), but the sweep after the lease takes it and runs it again. Two
    runs, one change: exactly one new subscription still charges, the one the change record
    names, and the other run's is ended."""
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, "Lease Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    task_id = uuid.UUID(str(task_id))

    gate = asyncio.Event()
    entered = asyncio.Event()
    held = {"n": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if request.method == "POST" and request.url.path == "/subscription" and held["n"] == 0:
            held["n"] += 1
            entered.set()
            await gate.wait()  # the first create is slow
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    first = asyncio.create_task(billing_outbox.run_task(task_id, now + timedelta(minutes=3)))
    await asyncio.wait_for(entered.wait(), timeout=30)
    # Within the first run's lease (claimed at +3 min, to +8 min) nobody else takes it.
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=5)) == "not_pending"
    second = await billing_outbox.run_task(task_id, now + timedelta(minutes=9))
    gate.set()
    first_outcome = await first
    assert (second, first_outcome) == ("scheduled", "duplicate_ended")
    (guard,) = owner_sql(
        "SELECT status, subscription_ref FROM billing_checkout WHERE kind = 'change' "
        "AND tenant_id = %s",
        tenant,
    )
    assert charging(paystack, old) == [guard[1]]
    assert guard[0] == "scheduled"
    assert len(paystack.subscriptions) == 3  # the old one, the change's, the ended duplicate
    assert "billing.plan_change_duplicate_ended" in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []


async def test_a_retry_starts_the_new_plan_on_the_date_kept_at_the_first_attempt(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review round 2, R2: the first attempt keeps the change's start date on the change
    record, read while the old subscription still renews. A retry uses it, never the next
    payment date of a subscription already disabled (which Paystack may no longer report)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Kept Date Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    due = paystack.subscriptions[old]["next_payment_date"]
    paystack.fail_once["/subscription"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    kept = owner_sql(
        "SELECT status, starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s",
        tenant,
    )
    assert kept == [("starting", datetime.fromisoformat(due.replace("Z", "+00:00")))]
    paystack.subscriptions[old]["next_payment_date"] = None  # disabled: no next payment
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    (new,) = charging(paystack, old)
    assert paystack.subscriptions[new]["next_payment_date"] == due
    assert change_tasks(owner_sql) == [("done", "scheduled")]
    assert alerts(staff) == []


def test_an_attempt_is_over_before_its_lease() -> None:
    """Review round 2, R1: an attempt's time budget is under the lease, so no other runner can
    claim a task while an attempt of it is still running."""
    assert timedelta(0) < billing_outbox.BUDGET < billing_outbox.LEASE


async def test_a_change_paystack_never_lets_start_leaves_the_plan_as_it_was(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review round 2, R2: Paystack never answers the disable, to the last attempt. The old
    subscription was never stopped and still renews, so nothing was lost and staff are not
    told; the outcome says the change was not made (nothing was undone)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Never Started Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription/disable"] = billing_outbox.MAX_ATTEMPTS
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    start = datetime.now(UTC)
    for k in range(1, 12):
        await jobs.sweep_once(start + timedelta(minutes=3 * k))
    assert paystack.subscriptions[old]["status"] == "active"
    assert len(paystack.subscriptions) == 1
    assert change_tasks(owner_sql) == [("failed", "change_not_made")]
    assert alerts(staff) == []
    view = await summary(client, tenant, headers)
    assert (view["changePending"], view["cancelAtPeriodEnd"]) == (False, False)


@pytest.mark.timing
async def test_a_change_attempt_out_of_time_is_retried_and_reuses_what_it_made(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 2, R1: an attempt has a time budget under the task's lease, so it is over
    before another runner may claim the task. Paystack makes the new subscription but its
    answer never comes: the attempt runs out of time and is a failed attempt (retried); the
    next one finds the subscription the first made and takes it."""
    stripe, paystack = billing
    monkeypatch.setattr(billing_outbox, "BUDGET", timedelta(seconds=1))
    tenant, headers = await workspace(client, login, "Slow Answer Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    task_id = uuid.UUID(str(task_id))
    never = asyncio.Event()
    held = {"n": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if request.method == "POST" and request.url.path == "/subscription" and not held["n"]:
            held["n"] += 1
            await never.wait()  # made at Paystack; the answer never comes
        return answer

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    outcome = await asyncio.wait_for(
        billing_outbox.run_task(task_id, now + timedelta(minutes=3)), timeout=60
    )
    assert (outcome, held["n"]) == ("retry", 1)
    assert change_tasks(owner_sql) == [("pending", "timeout")]
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    (made,) = charging(paystack, old)
    guard = owner_sql(
        "SELECT status, subscription_ref FROM billing_checkout WHERE kind = 'change' "
        "AND tenant_id = %s",
        tenant,
    )
    assert guard == [("scheduled", made)]
    assert len(paystack.subscriptions) == 2  # the old one and the one the first attempt made
    assert alerts(staff) == []


async def test_a_change_made_as_its_workspace_is_deleted_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 2, 4(b): the workspace is deleted while its change's calls are made. The
    deletion ends the old subscription, but the new one did not exist yet; the change record
    is gone, so the task keeps a tombstone of the new one and ends it."""
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, "Deleted Midway Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    task_id = uuid.UUID(str(task_id))
    monkeypatch.setattr(get_settings(), "billing_enabled", False)
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion",
        json={"confirmName": "Deleted Midway Ltd"},
        headers=headers,
    )
    assert r.status_code == 202, r.text
    monkeypatch.setattr(get_settings(), "billing_enabled", True)

    gate = asyncio.Event()
    entered = asyncio.Event()

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if request.method == "POST" and request.url.path == "/subscription":
            entered.set()
            await gate.wait()  # made at Paystack; the answer comes after the deletion
        return answer

    http.set_transport(httpx.MockTransport(route))
    run = asyncio.create_task(
        billing_outbox.run_task(task_id, datetime.now(UTC) + timedelta(minutes=3))
    )
    await asyncio.wait_for(entered.wait(), timeout=30)
    deletion = await _delete_now(owner_sql, tenant)
    gate.set()
    assert await run == "no_workspace_ended"
    (new,) = [code for code in paystack.subscriptions if code != old]
    assert paystack.subscriptions[new]["status"] == "non-renewing"
    assert paystack.subscriptions[old]["status"] == "non-renewing"
    assert charging(paystack, old) == []
    kept = owner_sql("SELECT provider, kind, ref, deletion_id::text FROM billing_tombstone")
    assert ("paystack", "subscription", new, deletion) in kept
    assert ("end_subscription", "paystack", new, "workspace_deleted", "done") in tasks(owner_sql)


async def test_a_stale_change_task_calls_nothing(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review round 2, mutant N11: a change task whose old subscription is no longer the
    workspace's (replaced since it was queued) makes no call: the subscription it names is not
    disabled and nothing is created; its record is failed (``stale``)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Stale Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    owner_sql(
        "UPDATE billing_account SET subscription_ref = 'SUB_replaced0000' WHERE tenant_id = %s",
        tenant,
    )
    calls = len(paystack.requests)
    outcome = await billing_outbox.run_task(
        uuid.UUID(str(task_id)), datetime.now(UTC) + timedelta(minutes=3)
    )
    assert outcome == "stale"
    assert len(paystack.requests) == calls
    assert paystack.subscriptions[old]["status"] == "active"
    assert len(paystack.subscriptions) == 1
    assert change_tasks(owner_sql) == [("failed", "stale")]
    guard = owner_sql(
        "SELECT status FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    )
    assert guard == [("failed",)]


async def test_a_renewal_paid_after_the_deletion_is_reported_and_one_before_is_not(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review round 2, mutant N7: an invoice event for a deleted workspace's subscription. One
    paid before the deletion was the workspace's and is not reported; one paid since is a
    payment for nothing, and staff are told (they refund it)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Renewed Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    sub = account(owner_sql, tenant)[2]
    await client.post(f"{base(tenant)}/cancel", headers=headers)
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Renewed Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    await _delete_now(owner_sql, tenant)
    future = paystack.subscriptions[sub]["next_payment_date"]
    paystack.subscriptions[sub]["next_payment_date"] = fake_paystack.iso(
        datetime.now(UTC) - timedelta(days=1)
    )
    before = paystack.event("invoice.update", sub)
    assert await deliver(client, "paystack", [before]) == [200]
    assert alerts(staff) == []
    paystack.subscriptions[sub]["next_payment_date"] = future
    since = paystack.event("invoice.update", sub)
    assert await deliver(client, "paystack", [since]) == [200]
    assert alerts(staff) == ["Cloudoptics billing: a payment for a deleted workspace"]
    assert [r[2] for r in event_rows(owner_sql)].count("deleted_workspace") == 2


# --- S5: checkouts that lapse, late and duplicate payments -----------------------------------


async def test_a_checkout_lapses_here_when_it_expires_at_stripe(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S5: the checkout's local expiry is the one Stripe holds for the session, and a
    lapsed checkout is expired at Stripe too, so it can no longer be paid."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Lapse Ltd")
    started = await checkout(client, tenant, headers)
    sid = session_of(started)
    expires = owner_sql(
        "SELECT extract(epoch FROM expires_at)::bigint FROM billing_checkout WHERE tenant_id = %s",
        tenant,
    )[0][0]
    assert expires == stripe.sessions[sid]["expires_at"]
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    assert (await summary(client, tenant, headers))["checkoutOpen"] is False
    await jobs.sweep_once(datetime.now(UTC))
    assert owner_sql("SELECT status FROM billing_checkout WHERE tenant_id = %s", tenant) == [
        ("expired",)
    ]
    assert stripe.sessions[sid]["status"] == "expired" and stripe.sessions[sid]["url"] is None
    assert [t[0] for t in tasks(owner_sql)] == ["expire_checkout"]
    again = await checkout(client, tenant, headers)
    assert again["checkoutId"] != started["checkoutId"]


@pytest.mark.parametrize(
    ("fails", "meanwhile", "outcome", "done_on"),
    [(1, "nothing", "expired", 2), (1, "paid", "complete", 2), (2, "nothing", "expired", 3)],
)
async def test_an_expire_stripe_answered_500_is_made_on_the_next_attempt_and_staff_not_told(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
    fails: int,
    meanwhile: str,
    outcome: str,
    done_on: int,
) -> None:
    """STRIPE-EXPIRE-5XX. Stripe answers the first expire of a lapsed checkout 500 and saves
    that 500 under the request's key ("Retries with the same key return the saved response,
    including ``500`` errors", Idempotent requests, read 1 Jan 2027). The outbox's next attempt
    reads the session and, still open, expires it under its own key: the session can no longer
    be paid, the task is done on the attempt after the last 500 and staff are told nothing.
    Paid in between, the session stays complete. Before the fix every retry got the saved 500
    and, after the eighth, staff were told a call had failed that a fresh request would have
    made. Two 500s are made good on attempt 3: every attempt has its own key (review N4)."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Retry Ltd")
    sid = session_of(await checkout(client, tenant, headers))
    stripe.fail_once[f"/v1/checkout/sessions/{sid}/expire"] = fails
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    start = datetime.now(UTC)
    await jobs.sweep_once(start)
    assert stripe.sessions[sid]["status"] == "open"
    assert tasks(owner_sql) == [("expire_checkout", "stripe", sid, "lapsed", "pending")]
    if meanwhile == "paid":
        stripe.pay(sid)
    for k in range(1, 11):  # past the outbox's 8 attempts, 2 minutes apart
        await jobs.sweep_once(start + timedelta(minutes=3 * k))
    assert stripe.sessions[sid]["status"] == outcome
    assert owner_sql("SELECT status, outcome, attempts FROM billing_task") == [
        ("done", outcome, done_on)
    ]
    assert alerts(staff) == []


async def test_an_expire_stripe_refuses_while_the_session_stays_open_tells_staff(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review of PR #278, N3. Stripe refuses the expire of a lapsed checkout with a status not
    worth retrying (403: "The API key doesn't have permissions to perform the request", Errors,
    read 1 Jan 2027) and the session stays ``open``, so it can still be paid. The task closes
    failed on that attempt and staff are told, never done as if the session had been expired."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Refused Ltd")
    sid = session_of(await checkout(client, tenant, headers))
    stripe.refuse[f"/v1/checkout/sessions/{sid}/expire"] = 403
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    start = datetime.now(UTC)
    for k in range(3):
        await jobs.sweep_once(start + timedelta(minutes=3 * k))
    assert stripe.sessions[sid]["status"] == "open"
    assert owner_sql("SELECT kind, status, outcome, attempts FROM billing_task ORDER BY kind") == [
        ("alert", "done", "sent", 1),
        ("expire_checkout", "failed", "provider_error", 1),
    ]
    assert alerts(staff) == ["Cloudoptics billing: a payment provider call failed"]


async def test_starting_a_checkout_expires_a_lapsed_one_first(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Again Ltd")
    started = await checkout(client, tenant, headers)
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    again = await checkout(client, tenant, headers, plan="growth")
    assert again["checkoutId"] != started["checkoutId"]
    assert stripe.sessions[session_of(started)]["status"] == "expired"


async def test_get_billing_writes_nothing(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review nit: reading the billing page changes no row (the lapse is applied by the sweep
    and the write paths)."""
    tenant, headers = await workspace(client, login, "Read Ltd")
    await checkout(client, tenant, headers)
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    before = owner_sql(
        "SELECT status, updated_at FROM billing_checkout WHERE tenant_id = %s", tenant
    )
    assert (await summary(client, tenant, headers))["checkoutOpen"] is False
    assert (await summary(client, tenant, headers))["checkoutOpen"] is False
    after = owner_sql(
        "SELECT status, updated_at FROM billing_checkout WHERE tenant_id = %s", tenant
    )
    assert before == after and after[0][0] == "open"
    assert tasks(owner_sql) == []


async def test_a_late_paystack_payment_with_no_plan_is_honoured(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S5: Paystack transactions do not expire, so a checkout that lapsed here can still
    be paid. With no other plan live, the payment is honoured, and the audit log says it came
    late."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Late Ltd")
    started = await checkout(client, tenant, headers, currency="NGN")
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    await jobs.sweep_once(datetime.now(UTC))
    assert owner_sql("SELECT status FROM billing_checkout WHERE tenant_id = %s", tenant) == [
        ("expired",)
    ]
    assert tasks(owner_sql) == []  # Paystack has no expiry call
    await deliver(client, "paystack", paystack.pay(f"co-{started['checkoutId']}"))
    view = await summary(client, tenant, headers)
    assert (view["plan"], view["status"]) == ("starter", "active")
    assert "billing.late_payment" in audit_actions(owner_sql, tenant)


async def test_a_late_payment_while_another_plan_is_live_is_ended_and_staff_are_told(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review S5: a lapsed checkout paid after another one bought a plan is a second
    subscription: it is ended at the provider and staff are told (a refund is theirs to give)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Twice Ltd")
    first = await checkout(client, tenant, headers, currency="NGN")
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    await paid_paystack(client, paystack, tenant, headers)
    bound = account(owner_sql, tenant)[2]
    late = paystack.pay(f"co-{first['checkoutId']}")
    await deliver(client, "paystack", late)
    duplicate = late[1]["data"]["subscription_code"]
    assert account(owner_sql, tenant)[2] == bound
    assert paystack.subscriptions[duplicate]["status"] == "non-renewing"
    assert paystack.subscriptions[bound]["status"] == "active"
    assert ("end_subscription", "paystack", duplicate, "second_subscription", "done") in tasks(
        owner_sql
    )
    assert alerts(staff) == ["Cloudoptics billing: a second subscription was ended"]
    assert "billing.late_payment" in audit_actions(owner_sql, tenant)


async def test_a_stripe_session_paid_as_it_lapsed_is_ended_when_another_plan_is_live(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review S5: the customer pays the first session just before it lapses here; the expiry
    call then finds it complete. A second checkout buys a plan; the first session's events then
    arrive: its subscription is cancelled at Stripe and staff are told."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Race Ltd")
    first = await checkout(client, tenant, headers)
    late = stripe.pay(session_of(first))  # paid at Stripe; no event delivered yet
    owner_sql(
        "UPDATE billing_checkout SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
        tenant,
    )
    await paid_stripe(client, stripe, tenant, headers)  # expires the first: Stripe says paid
    assert ("expire_checkout", "stripe", session_of(first), "lapsed", "done") in tasks(owner_sql)
    bound = account(owner_sql, tenant)[2]
    await deliver(client, "stripe", late)
    duplicate = late[0]["data"]["object"]["id"]
    assert account(owner_sql, tenant)[2] == bound != duplicate
    assert stripe.subscriptions[duplicate]["status"] == "canceled"
    assert stripe.subscriptions[bound]["status"] == "active"
    assert alerts(staff) == ["Cloudoptics billing: a second subscription was ended"]


@pytest.mark.parametrize("provider", ["stripe", "paystack"])
async def test_a_wrong_amount_ends_the_subscription_and_staff_are_told(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
    provider: str,
) -> None:
    """Review S5: a payment of another amount than the price chosen buys nothing; the
    subscription it created is ended at the provider (not only audited) and staff are told."""
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, "Short Ltd")
    if provider == "stripe":
        started = await checkout(client, tenant, headers)
        stripe.sessions[session_of(started)]["amount_total"] = 1
        events = stripe.pay(session_of(started))
        sub = events[0]["data"]["object"]["id"]
    else:
        started = await checkout(client, tenant, headers, currency="NGN")
        events = paystack.pay(f"co-{started['checkoutId']}", amount=5000)
        sub = events[1]["data"]["subscription_code"]
    await deliver(client, provider, events)
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert (await summary(client, tenant, headers))["plan"] == "free"
    if provider == "stripe":
        assert stripe.subscriptions[sub]["status"] == "canceled"
    else:
        assert paystack.subscriptions[sub]["status"] == "non-renewing"
    assert ("end_subscription", provider, sub, "amount_mismatch", "done") in tasks(owner_sql)
    assert alerts(staff) == ["Cloudoptics billing: a payment of the wrong amount was refused"]
    assert {r[1] for r in event_rows(owner_sql)} <= {"done", "ignored"}


async def test_an_event_given_up_on_tells_staff(
    client: AsyncClient,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,
) -> None:
    """Review S5: an event still not applied after every attempt is closed as failed, and staff
    are told which (provider and event type; never the body)."""
    stripe, _ = billing
    customer = "cus_" + "a" * 14
    sub = stripe.subscription(customer, next(iter(stripe.prices.values())))
    event = stripe.event("customer.subscription.updated", sub)
    await hook(client, "stripe", event)
    assert [r[1:3] for r in event_rows(owner_sql)] == [("pending", "unknown")]
    owner_sql("UPDATE billing_event SET attempts = %s", jobs.MAX_ATTEMPTS)
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))
    assert [r[1] for r in event_rows(owner_sql)] == ["failed"]
    assert alerts(staff) == ["Cloudoptics billing: an event could not be applied"]
    assert event["id"] in staff.sent[-1].text and customer not in staff.sent[-1].text


async def test_a_closed_event_is_never_read_again(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S8 (mutant M1 survived): the claim takes only a pending event. Processing a done
    event again reads nothing from the provider and changes nothing."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Once Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=5))  # the ones that waited
    closed = sorted(event_rows(owner_sql))
    assert {r[1] for r in closed} == {"done"}
    calls = len(stripe.requests)
    for event in events:
        assert await jobs.process_event("stripe", event["id"]) == "not_pending"
    assert len(stripe.requests) == calls
    assert sorted(event_rows(owner_sql)) == closed  # no attempt counted


# --- S6: cancel and resume -------------------------------------------------------------------


async def test_cancel_and_resume_back_and_forth_show_what_stripe_holds(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review S6 (reviewer RV3): Stripe answers a reused idempotency key with the saved first
    response, so a key per minute made a cancel after a resume in the same minute a no-op that
    still showed "set to end". Each request has its own key, and the page shows the
    subscription as Stripe holds it after the call."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Toggle Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    sub = events[0]["data"]["object"]["id"]
    fixed = time.time()
    from cloudoptics.billing import routes

    monkeypatch.setattr(routes.time, "time", lambda: fixed)
    for path in ("cancel", "resume", "cancel", "resume", "cancel"):
        view = (await client.post(f"{base(tenant)}/{path}", headers=headers)).json()
        held = stripe.subscriptions[sub]["cancel_at_period_end"]
        assert held is (path == "cancel"), path
        assert view["cancelAtPeriodEnd"] is held, path
    keys = [
        r.headers["idempotency-key"]
        for r in stripe.requests
        if r.method == "POST" and r.url.path == f"/v1/subscriptions/{sub}"
    ]
    assert len(keys) == 5 and len(set(keys)) == 5


async def test_after_a_cancel_the_page_shows_what_stripe_holds_then(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S6: after the call the subscription is read again, so the page shows what Stripe
    holds then, not the call's own answer. Here someone keeps the plan in the Stripe Dashboard
    just after our cancel was answered."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Dashboard Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    sub = events[0]["data"]["object"]["id"]

    def kept_in_the_dashboard() -> None:
        stripe.subscriptions[sub]["cancel_at_period_end"] = False

    stripe.after_post.append(kept_in_the_dashboard)
    view = (await client.post(f"{base(tenant)}/cancel", headers=headers)).json()
    assert stripe.subscriptions[sub]["cancel_at_period_end"] is False
    assert view["cancelAtPeriodEnd"] is False
    assert view["status"] == "active"


# --- S7: the price of a change, before it is made --------------------------------------------


async def test_a_stripe_upgrade_preview_is_what_is_charged(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review S7: before an upgrade the admin sees what will be charged now, from Stripe's own
    invoice preview (the proration lines); the change then uses the same proration date, so
    the charge is the amount shown (WCAG 2.2 SC 3.3.4: reviewed before it is submitted)."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Preview Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    sub = events[0]["data"]["object"]["id"]
    item = stripe.subscriptions[sub]["items"]["data"][0]
    for key in ("current_period_start", "current_period_end"):
        item[key] -= 10 * 24 * 3600  # ten days into the month
    r = await client.post(
        f"{base(tenant)}/change/preview", json={"plan": "growth"}, headers=headers
    )
    assert r.status_code == 200, r.text
    preview = r.json()
    assert (preview["plan"], preview["upgrade"], preview["when"], preview["currency"]) == (
        "growth",
        True,
        "now",
        "USD",
    )
    asked = parse_qs(stripe.requests[-1].content.decode())
    assert stripe.requests[-1].url.path == "/v1/invoices/create_preview"
    assert asked["subscription"] == [sub]
    assert asked["subscription_details[proration_date]"] == [str(preview["prorationDate"])]
    growth = catalogue.load().price("growth", "USD", "month")
    starter = catalogue.load().price("starter", "USD", "month")
    assert growth is not None and starter is not None
    at = preview["prorationDate"]
    expected = fake_stripe.prorated(growth.amount_minor, item, at) - fake_stripe.prorated(
        starter.amount_minor, item, at
    )
    assert 60 <= expected <= 70  # two thirds of the month left: about 2/3 of $1.00
    assert preview["amountDue"] == catalogue.amount_text(expected, "USD")
    # The web's confirm step reads this answer (apps/web/src/api/billingCaptures.test.ts); what
    # changes with the second it is previewed is fixed.
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    shown = {**preview, "startsAt": "2027-01-25T09:00:00Z", "prorationDate": 1800000000}
    (WEB_FIXTURES / "billing.preview.json").write_text(
        json.dumps({**shown, "amountDue": "0.67"}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    r = await client.post(
        f"{base(tenant)}/change",
        json={"plan": "growth", "prorationDate": preview["prorationDate"]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    update = parse_qs(
        next(
            q.content.decode()
            for q in reversed(stripe.requests)
            if q.method == "POST" and q.url.path == f"/v1/subscriptions/{sub}"
        )
    )
    assert update["proration_date"] == [str(preview["prorationDate"])]
    charged = stripe.invoices[stripe.subscriptions[sub]["latest_invoice"]]["amount_due"]
    assert charged == expected


async def test_a_downgrade_and_a_paystack_change_preview_say_when_and_charge_nothing_now(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
) -> None:
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, "Down Ltd")
    await paid_stripe(client, stripe, tenant, headers)
    await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    calls = len(stripe.requests)
    r = await client.post(
        f"{base(tenant)}/change/preview", json={"plan": "starter"}, headers=headers
    )
    preview, view = r.json(), await summary(client, tenant, headers)
    assert (preview["upgrade"], preview["when"], preview["amountDue"]) == (
        False,
        "period_end",
        "0.00",
    )
    assert preview["startsAt"] == view["periodEnd"] and preview["newAmount"] == "1.00"
    assert len(stripe.requests) == calls  # nothing to ask Stripe

    naira, headers = await workspace(client, login, "Naira Change Ltd")
    await paid_paystack(client, paystack, naira, headers)
    calls = len(paystack.requests)
    r = await client.post(f"{base(naira)}/change/preview", json={"plan": "growth"}, headers=headers)
    preview, view = r.json(), await summary(client, naira, headers)
    assert (preview["upgrade"], preview["when"], preview["amountDue"]) == (
        True,
        "period_end",
        "0.00",
    )
    assert preview["startsAt"] == view["periodEnd"] and preview["currency"] == "NGN"
    assert len(paystack.requests) == calls


async def test_a_stale_proration_date_is_refused(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
) -> None:
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Stale Ltd")
    await paid_stripe(client, stripe, tenant, headers)
    for stamp in (int(time.time()) - 2 * 3600, int(time.time()) + 600):
        r = await client.post(
            f"{base(tenant)}/change",
            json={"plan": "growth", "prorationDate": stamp},
            headers=headers,
        )
        assert (r.status_code, r.json()["code"]) == (409, "preview_expired")


# --- Smaller review points -------------------------------------------------------------------


async def test_plan_changes_are_refused_while_past_due(
    client: AsyncClient,
    login: Any,
    billing: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review nit: a change while an invoice is unpaid could credit time that was never paid
    (Stripe, "Prorations and unpaid invoices"): refused until it is paid. The grace shown is
    the setting's (founder decision D5), from when Stripe says the payment failed."""
    stripe, _ = billing
    tenant, headers = await workspace(client, login, "Owing Ltd")
    events = await paid_stripe(client, stripe, tenant, headers)
    sub = events[0]["data"]["object"]["id"]
    failed_at = stripe.subscriptions[sub]["items"]["data"][0]["current_period_start"]
    stripe.set_status(sub, "past_due")
    await hook(
        client, "stripe", stripe.event("customer.subscription.updated", stripe.subscriptions[sub])
    )
    view = await summary(client, tenant, headers)
    assert view["status"] == "past_due"
    due = datetime.fromisoformat(view["pastDueUntil"])
    assert due == datetime.fromtimestamp(failed_at, UTC) + timedelta(days=14)
    monkeypatch.setattr(get_settings(), "billing_past_due_grace_days", 3)
    view = await summary(client, tenant, headers)
    assert datetime.fromisoformat(view["pastDueUntil"]) == datetime.fromtimestamp(
        failed_at, UTC
    ) + timedelta(days=3)
    assert {p["unavailable"] for p in view["plans"] if p["plan"] != "starter"} == {"past_due"}
    for path in ("change", "change/preview"):
        r = await client.post(f"{base(tenant)}/{path}", json={"plan": "growth"}, headers=headers)
        assert (r.status_code, r.json()["code"]) == (409, "past_due"), path


async def test_plans_a_workspace_cannot_choose_say_why(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review nit (web, Billing.tsx): a plan ended at Paystack with paid time left still runs
    to the period end, so no plan can be bought until then; the API says so per plan rather
    than offering buttons it refuses."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Ended Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    sub = account(owner_sql, tenant)[2]
    paystack.subscriptions[sub]["status"] = "cancelled"
    await hook(client, "paystack", paystack.event("subscription.disable", sub))
    view = await summary(client, tenant, headers)
    assert (view["status"], view["effectivePlan"]) == ("canceled", "starter")
    reasons = {p["plan"]: p["unavailable"] for p in view["plans"]}
    assert reasons == {"free": None, "starter": "current", "growth": "ending", "scale": "ending"}
    r = await client.post(
        f"{base(tenant)}/checkout", json={"plan": "growth", "currency": "NGN"}, headers=headers
    )
    assert (r.status_code, r.json()["code"]) == (409, "already_subscribed")


async def test_webhook_addresses_are_a_setting_and_a_refusal_is_logged(
    client: AsyncClient,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Review nit: the published addresses are a setting (a provider announces a change; it is
    set with no release), and a refusal is logged with the address, so a missed change shows."""
    stripe, _ = billing
    s = get_settings()
    monkeypatch.setattr(s, "billing_webhook_check_ip", True)
    monkeypatch.setattr(s, "client_ip_header", "do-connecting-ip")
    event = stripe.event("payment_intent.created", {"id": "pi_1", "object": "payment_intent"})
    body, signed = fake_stripe.signed(event)

    async def send(address: str) -> int:
        headers = {**signed, "do-connecting-ip": address}
        r = await client.post("/v1/billing/webhooks/stripe", content=body, headers=headers)
        return r.status_code

    assert await send("3.18.12.63") == 200  # on Stripe's published list
    with caplog.at_level(logging.WARNING, logger="cloudoptics.billing.routes"):
        assert await send("198.51.100.7") == 403
    assert any("198.51.100.7" in r.getMessage() for r in caplog.records)
    monkeypatch.setattr(s, "billing_stripe_webhook_ips", "198.51.100.7")
    owner_sql("DELETE FROM billing_event")
    assert await send("198.51.100.7") == 200
    assert await send("3.18.12.63") == 403


def test_the_webhook_address_settings_refuse_anything_but_addresses() -> None:
    from pydantic import ValidationError

    from cloudoptics.platform.settings import Settings

    for bad in ("", "not-an-ip", "3.18.12.63,example.com"):
        with pytest.raises(ValidationError):
            Settings(billing_stripe_webhook_ips=bad)
    for bad_days in (0, 61):
        with pytest.raises(ValidationError):
            Settings(billing_past_due_grace_days=bad_days)
    assert Settings().billing_past_due_grace_days == 14
    assert "3.18.12.63" in Settings().billing_webhook_ips("stripe")
    assert Settings().billing_webhook_ips("paystack") == {
        "52.31.139.75",
        "52.49.173.169",
        "52.214.14.220",
    }
