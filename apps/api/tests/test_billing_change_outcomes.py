"""What a Paystack plan change leaves behind when Paystack's answers are late or lost (PR #228
review round 3, ADR-032 section 6).

F1: the last attempt fails (refused, out of time, no answer) after Paystack may have made the
new subscription. Before the outcome is chosen, the change looks for what it made: one found
while the old subscription no longer renews is taken as the change (``adopted_late``); one
found while the old one renews again is ended; when the look itself gets no answer, staff are
told to check both subscriptions, never to enable the old one.

F2: Paystack commits a create after the change looked for it. The stray is found and ended in
three places, with the same matching rules: when the change is recorded, by the sweep before
the start date, and by the stray's own ``subscription.create`` webhook.

Nit 9-a: a workspace deletion run in a session that can read every workspace's checkouts (the
scheduler's flag on) still touches only its own workspace's.

Everything runs against the fakes, which copy Paystack's documented shapes; jobs run inline."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from test_data_deletion import Outbox, outbox, workspace  # noqa: F401 - fixture

from cloudoptics.billing import changes, jobs
from cloudoptics.billing import outbox as billing_outbox
from cloudoptics.billing import service as billing_service
from cloudoptics.billing.providers import http, registry
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.settings import get_settings

from . import fake_paystack
from .test_billing_lifecycle import (  # noqa: F401 - fixtures
    _delete_now,
    _empty_outbox,
    account,
    alerts,
    change_tasks,
    charging,
    second_workspace,
    staff,
    tasks,
)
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
    summary,
)

pytestmark = pytest.mark.usefixtures("database")

UNKNOWN = "Cloudoptics billing: a plan change's outcome is not known"
NOT_UNDONE = "Cloudoptics billing: a plan change could not be undone"


async def _pending_change(
    client: AsyncClient, login: Any, owner_sql: Any, paystack: Any, name: str
) -> tuple[str, dict, str, uuid.UUID]:
    """A workspace on a Paystack plan whose change to Growth is queued: the first attempt kept
    the start date but got no answer to the disable, so the task waits for its retry."""
    tenant, headers = await workspace(client, login, name)
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    return tenant, headers, old, uuid.UUID(str(task_id))


def _last_attempt_next(owner_sql: Any, task_id: uuid.UUID) -> None:
    owner_sql(
        "UPDATE billing_task SET attempts = %s WHERE id = %s",
        billing_outbox.MAX_ATTEMPTS - 1,
        str(task_id),
    )


def _record(owner_sql: Any, tenant: str) -> list[tuple[Any, ...]]:
    return owner_sql(
        "SELECT status, subscription_ref FROM billing_checkout WHERE kind = 'change' "
        "AND tenant_id = %s",
        tenant,
    )


def _texts(box: Outbox) -> list[str]:
    return [e.text for e in box.sent if e.tag == "billing_alert"]


def _is_create(request: httpx.Request) -> bool:
    return request.method == "POST" and request.url.path == "/subscription"


def _is_list(request: httpx.Request) -> bool:
    return request.method == "GET" and request.url.path == "/subscription"


class Late:
    """Paystack commits a create later than it answers: the first create is answered 503 with
    nothing made, and made when ``commit`` is called (Paystack's ``fail_once`` copy, held)."""

    def __init__(self, stripe: Any, paystack: Any) -> None:
        self.stripe, self.paystack = stripe, paystack
        self.held: httpx.Request | None = None
        self.after_enable = False

    async def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return self.stripe.handle(request)
        if _is_create(request) and self.held is None:
            self.held = request
            return httpx.Response(503, json={"status": False, "message": "Service unavailable"})
        answer = self.paystack.handle(request)
        if (
            self.after_enable
            and request.method == "POST"
            and request.url.path == "/subscription/enable"
        ):
            self.commit()
        return answer

    def commit(self) -> str:
        """Paystack makes the held create now; returns the new subscription's code."""
        assert self.held is not None
        before = set(self.paystack.subscriptions)
        assert self.paystack.handle(self.held).status_code == 200
        (made,) = set(self.paystack.subscriptions) - before
        return str(made)


# --- F1: the last attempt looks for what it made before choosing its outcome ----------------


async def test_the_last_attempt_adopts_a_subscription_paystack_made_and_never_reported(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F1: on the last attempt Paystack makes the new subscription, but its
    answer is a 503 and the change's own look after the error gets no answer either. The old
    subscription is disabled. Before choosing the outcome the change looks again, finds the
    new one, and takes it as the change: recorded as scheduled, audited as adopted late, and
    no staff alert (nothing to enable, nothing charging twice)."""
    stripe, paystack = billing
    tenant, headers, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Adopted Ltd"
    )
    _last_attempt_next(owner_sql, task_id)
    seen = {"created": False, "list_after": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if _is_create(request) and not seen["created"]:
            seen["created"] = True
            paystack.handle(request)  # made at Paystack
            return httpx.Response(503, json={"status": False, "message": "Service unavailable"})
        if _is_list(request) and seen["created"] and not seen["list_after"]:
            seen["list_after"] += 1  # the look right after the error gets no answer
            return httpx.Response(503, json={"status": False, "message": "Service unavailable"})
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    outcome = await billing_outbox.run_task(task_id, datetime.now(UTC) + timedelta(minutes=3))
    assert outcome == "adopted_late"
    (made,) = charging(paystack, old)
    assert paystack.subscriptions[old]["status"] == "non-renewing"
    assert _record(owner_sql, tenant) == [("scheduled", made)]
    assert change_tasks(owner_sql) == [("done", "adopted_late")]
    actions = audit_actions(owner_sql, tenant)
    assert "billing.plan_change_adopted_late" in actions
    assert "billing.plan_change_failed" not in actions
    assert alerts(staff) == []
    view = await summary(client, tenant, headers)
    assert view["scheduledChange"]["plan"] == "growth" and view["cancelAtPeriodEnd"] is True


@pytest.mark.timing
async def test_a_last_attempt_out_of_time_after_paystack_made_the_change_adopts_it(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 3, F1 (the verifier's P1b): the last attempt runs out of time after
    Paystack made the new subscription; the cancellation skips the change's own look. The
    task is abandoned, and abandoning looks first: the new subscription is taken as the change,
    and staff get no alert telling them to enable the old one (that would charge twice) nor
    one telling them to make the call by hand."""
    stripe, paystack = billing
    monkeypatch.setattr(billing_outbox, "BUDGET", timedelta(seconds=1))
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Last Attempt Ltd"
    )
    _last_attempt_next(owner_sql, task_id)
    never = asyncio.Event()
    held = {"n": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if _is_create(request) and not held["n"]:
            held["n"] += 1
            await never.wait()  # made at Paystack; the answer never comes
        return answer

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    outcome = await asyncio.wait_for(
        billing_outbox.run_task(task_id, now + timedelta(minutes=3)), timeout=60
    )
    assert outcome == "failed"
    (made,) = charging(paystack, old)
    assert _record(owner_sql, tenant) == [("scheduled", made)]
    assert change_tasks(owner_sql) == [("failed", "timeout")]
    assert "billing.plan_change_adopted_late" in audit_actions(owner_sql, tenant)
    for k in range(1, 4):
        await jobs.sweep_once(now + timedelta(minutes=10 + 6 * k))
    assert charging(paystack, old) == [made]
    assert alerts(staff) == []


@pytest.mark.parametrize("lapsed", [False, True])
async def test_a_create_paystack_commits_as_the_change_is_undone_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    lapsed: bool,
) -> None:
    """Review round 3, F1: on the last attempt the create is answered 503 with nothing made
    yet, so the old subscription is enabled again; Paystack commits the create as the enable
    is answered. The look before the outcome finds it while the old one renews: it is ended
    and audited, so the customer is never charged twice, and the outcome is still undone.
    ``lapsed`` (review round 8, the reviewer's L10 and L11): also a Growth checkout that
    lapsed here an hour ago unpaid; taking the look's answer and closing the change both ask
    Verify Transaction first, so it holds nothing back."""
    stripe, paystack = billing
    tenant, headers, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, f"Undone Late {lapsed} Ltd"
    )
    if lapsed:
        await _lapsed_checkout(client, login, owner_sql, paystack, headers, "unpaid")
    _last_attempt_next(owner_sql, task_id)
    late = Late(stripe, paystack)
    late.after_enable = True
    http.set_transport(httpx.MockTransport(late.route))
    outcome = await billing_outbox.run_task(task_id, datetime.now(UTC) + timedelta(minutes=3))
    assert outcome == "change_undone"
    assert paystack.subscriptions[old]["status"] == "active"
    assert len(paystack.subscriptions) == 2
    assert charging(paystack, old) == []  # the late one was ended
    assert _record(owner_sql, tenant) == [("failed", None)]
    actions = audit_actions(owner_sql, tenant)
    assert "billing.plan_change_duplicate_ended" in actions
    assert "billing.plan_change_failed" in actions
    assert alerts(staff) == []


async def test_a_last_attempt_that_cannot_look_tells_staff_to_check_both_and_not_to_enable(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F1: the last attempt's create gets no answer, the old subscription is
    enabled again, and then Paystack answers nothing more: whether a new subscription exists
    is unknown. The outcome says so and staff are told to check both subscriptions; the alert
    never tells them to enable the old one (with a new one there, that charges twice)."""
    stripe, paystack = billing
    tenant, _, _, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Unknown Look Ltd"
    )
    _last_attempt_next(owner_sql, task_id)
    down = {"now": False}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if _is_create(request) or (down["now"] and request.method == "GET"):
            return httpx.Response(503, json={"status": False, "message": "Service unavailable"})
        answer = paystack.handle(request)
        if request.url.path == "/subscription/enable":
            down["now"] = True
        return answer

    http.set_transport(httpx.MockTransport(route))
    outcome = await billing_outbox.run_task(task_id, datetime.now(UTC) + timedelta(minutes=3))
    assert outcome == "change_unknown"
    assert change_tasks(owner_sql) == [("failed", "change_unknown")]
    assert _record(owner_sql, tenant) == [("failed", None)]
    assert alerts(staff) == [UNKNOWN]
    (text,) = _texts(staff)
    assert "both" in text and "nable" not in text


async def test_a_subscription_found_beside_an_old_plan_that_cannot_be_read_is_not_taken(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F1: the last attempt's create is made at Paystack but answered 503, and
    afterwards the old subscription cannot be read. The new one is found, but whether the old
    one still renews is unknown: the new one is neither taken nor ended, and staff are told
    to check both."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Unread Beside Ltd"
    )
    _last_attempt_next(owner_sql, task_id)
    seen = {"created": False, "list_after": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        unavailable = httpx.Response(503, json={"status": False, "message": "Unavailable"})
        if _is_create(request) and not seen["created"]:
            seen["created"] = True
            paystack.handle(request)  # made at Paystack
            return unavailable
        if seen["created"] and request.method == "GET" and request.url.path.endswith(old):
            return unavailable
        if _is_list(request) and seen["created"] and not seen["list_after"]:
            seen["list_after"] += 1
            return unavailable
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    outcome = await billing_outbox.run_task(task_id, datetime.now(UTC) + timedelta(minutes=3))
    assert outcome == "change_unknown"
    assert len(charging(paystack, old)) == 1  # neither taken nor ended
    assert _record(owner_sql, tenant) == [("failed", None)]
    assert alerts(staff) == [UNKNOWN]


@pytest.mark.parametrize("enable_answers", [503, 200])
async def test_a_failed_change_whose_old_plan_cannot_be_read_again_is_never_not_made(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    enable_answers: int,
) -> None:
    """Review round 3 (the verifier's P4): Paystack refuses the create; the enable is answered
    503 (not undone) or 200 (undone); every read of the old subscription after that is a 503,
    while the look for a new one is answered (none). Never ``change_not_made``: staff are told
    unless Paystack confirmed the enable, and then to enable it (no new one exists)."""
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, f"Unread {enable_answers} Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    paystack.refuse["/subscription"] = 400
    if enable_answers == 503:
        paystack.fail_once["/subscription/enable"] = 1
    seen = {"enable": False}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if request.method == "POST" and request.url.path == "/subscription/enable":
            seen["enable"] = True
        if seen["enable"] and request.method == "GET" and request.url.path.endswith(old):
            return httpx.Response(503, json={"status": False, "message": "Unavailable"})
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    if enable_answers == 503:
        assert change_tasks(owner_sql) == [("failed", "change_not_undone")]
        assert alerts(staff) == [NOT_UNDONE]
    else:
        assert change_tasks(owner_sql) == [("failed", "change_undone")]
        assert alerts(staff) == []


# --- F2: a create Paystack commits after the change looked ------------------------------------


@pytest.mark.parametrize("lapsed", [False, True])
async def test_a_late_create_found_when_the_change_is_recorded_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    lapsed: bool,
) -> None:
    """Review round 3, F2(a): attempt 2's create is answered 503 with nothing made; attempt 3
    looks, finds nothing and makes its own, and Paystack commits attempt 2's create as attempt
    3's is answered. Recording the change looks again: the other one is ended and audited,
    and the recorded one is kept. ``lapsed`` (review round 8, the reviewer's L9): also a
    Growth checkout that lapsed here an hour ago unpaid; recording asks Verify Transaction
    first, so it holds nothing back."""
    stripe, paystack = billing
    tenant, headers, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, f"Recorded Late {lapsed} Ltd"
    )
    if lapsed:
        await _lapsed_checkout(client, login, owner_sql, paystack, headers, "unpaid")
    late = Late(stripe, paystack)
    http.set_transport(httpx.MockTransport(late.route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "retry"
    strays: list[str] = []

    async def commit_with_the_next(request: httpx.Request) -> httpx.Response:
        answer = await late.route(request)
        if _is_create(request) and not strays:
            strays.append(late.commit())
        return answer

    http.set_transport(httpx.MockTransport(commit_with_the_next))
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    ((status, kept),) = _record(owner_sql, tenant)
    assert status == "scheduled" and kept != strays[0]
    assert charging(paystack, old) == [kept]
    assert paystack.subscriptions[strays[0]]["status"] == "non-renewing"
    assert "billing.plan_change_duplicate_ended" in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []


async def test_recording_a_change_never_ends_a_subscription_another_workspace_holds(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F2(a): one payer's two workspaces. While B's retried change makes its
    subscription, a subscription for the same customer, plan and start appears that workspace
    A holds (A's plan). Recording B's change looks and finds both: B keeps its own and ends
    neither, since A holds the other."""
    stripe, paystack = billing
    tenant, headers, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Recording B Ltd"
    )
    holder = await second_workspace(client, headers, "Holding A Ltd")
    await paid_paystack(client, paystack, holder, headers)
    customer = paystack.subscriptions[old]["customer"]
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    )[0]
    (code,) = [c for c, p in paystack.plans.items() if p["name"] == "growth month"]
    held: list[str] = []

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if _is_create(request) and not held:
            other = paystack._subscription(customer, paystack.plans[code], starts)
            held.append(other["subscription_code"])
            owner_sql(
                "UPDATE billing_account SET subscription_ref = %s WHERE tenant_id = %s",
                held[0],
                holder,
            )
        return answer

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "scheduled"
    ((status, kept),) = _record(owner_sql, tenant)
    assert status == "scheduled" and held and kept != held[0]
    assert paystack.subscriptions[held[0]]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[3] == "duplicate_change"] == []
    assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []


@pytest.mark.parametrize("found_by", ["webhook", "sweep"])
async def test_a_create_committed_after_the_change_was_recorded_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    found_by: str,
) -> None:
    """Review round 3, F2(b) and (c) (the verifier's P1a, without a clock): attempt 2's create
    is committed by Paystack after attempt 3 made and recorded its own. The stray is found by
    its own ``subscription.create`` webhook, or by the sweep before the start date, and ended;
    the recorded one is kept."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, f"Committed Late {found_by} Ltd"
    )
    late = Late(stripe, paystack)
    http.set_transport(httpx.MockTransport(late.route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "retry"
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    stray = late.commit()
    ((_, kept),) = _record(owner_sql, tenant)
    assert sorted(charging(paystack, old)) == sorted([kept, stray])
    if found_by == "webhook":
        answer = await hook(client, "paystack", paystack.event("subscription.create", stray))
        assert answer.status_code == 200
        assert ("paystack", "done", "duplicate_ended", 1) in event_rows(owner_sql)
    else:
        await jobs.sweep_once(now + timedelta(minutes=30))  # too soon: not looked at yet
        assert sorted(charging(paystack, old)) == sorted([kept, stray])
        await jobs.sweep_once(now + timedelta(hours=2))
    assert charging(paystack, old) == [kept]
    assert ("end_subscription", "paystack", stray, "duplicate_change", "done") in tasks(owner_sql)
    assert "billing.plan_change_duplicate_ended" in audit_actions(owner_sql, tenant)
    assert _record(owner_sql, tenant) == [("scheduled", kept)]
    assert alerts(staff) == []


@pytest.mark.timing
async def test_a_create_paystack_commits_after_the_retry_looked_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 3, F2 (the verifier's P1a, as written): attempt 2 sends the create and
    runs out of time before Paystack commits it; attempt 3 looks, finds nothing and makes its
    own; then Paystack commits attempt 2's. Its webhook finds it: no subscription is left
    charging that no workspace holds."""
    stripe, paystack = billing
    monkeypatch.setattr(billing_outbox, "BUDGET", timedelta(seconds=1))
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Late Commit Ltd"
    )
    release = asyncio.Event()
    late: list[asyncio.Task[httpx.Response]] = []

    async def commit_later(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return paystack.handle(request)

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if _is_create(request) and not late:
            late.append(asyncio.create_task(commit_later(request)))
            await asyncio.Event().wait()  # no answer: the attempt runs out of time
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    first = await asyncio.wait_for(
        billing_outbox.run_task(task_id, now + timedelta(minutes=3)), timeout=60
    )
    assert first == "retry"
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    release.set()
    await late[0]
    ((_, kept),) = _record(owner_sql, tenant)
    (stray,) = [code for code in charging(paystack, old) if code != kept]
    await hook(client, "paystack", paystack.event("subscription.create", stray))
    assert charging(paystack, old) == [kept]
    assert alerts(staff) == []


@pytest.mark.parametrize("found_by", ["webhook", "sweep"])
async def test_a_create_committed_after_the_change_was_undone_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    found_by: str,
) -> None:
    """Review round 3, F2 (the last-attempt variant): the last attempt's create is answered
    503 with nothing made, the old subscription is enabled again and the change is failed;
    then Paystack commits the create. Old and new would both charge: the stray is found by
    its webhook or by the sweep, and ended."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, f"Undone Then Made {found_by} Ltd"
    )
    _last_attempt_next(owner_sql, task_id)
    late = Late(stripe, paystack)
    http.set_transport(httpx.MockTransport(late.route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "change_undone"
    stray = late.commit()
    assert paystack.subscriptions[old]["status"] == "active"
    assert charging(paystack, old) == [stray]
    if found_by == "webhook":
        answer = await hook(client, "paystack", paystack.event("subscription.create", stray))
        assert answer.status_code == 200
        assert ("paystack", "done", "duplicate_ended", 1) in event_rows(owner_sql)
    else:
        await jobs.sweep_once(now + timedelta(hours=2))
    assert charging(paystack, old) == []
    assert paystack.subscriptions[old]["status"] == "active"
    assert "billing.plan_change_duplicate_ended" in audit_actions(owner_sql, tenant)
    assert _record(owner_sql, tenant) == [("failed", None)]
    assert alerts(staff) == []


@pytest.mark.parametrize("found_by", ["webhook", "sweep"])
async def test_a_late_create_beside_an_old_plan_that_will_end_is_reported_not_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    found_by: str,
) -> None:
    """Review round 3, F2: the last attempt cannot enable the old subscription again (staff
    were told it could not be undone), and then Paystack commits the create. The new one is
    the only plan that will charge: it is not ended, and staff are told to check both before
    acting on the first alert."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, f"Ends Then Made {found_by} Ltd"
    )
    _last_attempt_next(owner_sql, task_id)
    paystack.refuse["/subscription/enable"] = 400
    late = Late(stripe, paystack)
    http.set_transport(httpx.MockTransport(late.route))
    now = datetime.now(UTC)
    outcome = await billing_outbox.run_task(task_id, now + timedelta(minutes=3))
    assert outcome == "change_not_undone"
    assert alerts(staff) == [NOT_UNDONE]
    stray = late.commit()
    if found_by == "webhook":
        answer = await hook(client, "paystack", paystack.event("subscription.create", stray))
        assert answer.status_code == 200
        assert ("paystack", "done", "change_unknown", 1) in event_rows(owner_sql)
    else:
        await jobs.sweep_once(now + timedelta(hours=2))
    assert charging(paystack, old) == [stray]
    assert _record(owner_sql, tenant) == [("failed", None)]
    assert alerts(staff) == [NOT_UNDONE, UNKNOWN]
    assert "nable" not in _texts(staff)[1]


async def test_the_sweep_looks_once_after_the_change_and_once_before_it_starts(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review round 3, F2(b): the sweep looks for strays of a recorded change an hour after it
    was recorded (the outbox has given up on every attempt by then) and again in the hour
    before it starts (every stray first charges at the start date); not in between, and not
    after the start (the change is then applied)."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Looked Twice Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((status, _),) = _record(owner_sql, tenant)
    assert status == "scheduled"
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    )[0]
    now = datetime.now(UTC)

    def looks() -> int:
        return sum(1 for q in paystack.requests if q.url.path.startswith("/customer/"))

    seen = []
    for at in (
        now + timedelta(minutes=30),
        now + timedelta(hours=2),
        now + timedelta(hours=3),
        starts - timedelta(minutes=50),
        starts - timedelta(minutes=10),
        starts + timedelta(minutes=10),
    ):
        before = looks()
        await jobs.sweep_once(at)
        seen.append(looks() - before)
    assert seen == [0, 1, 0, 1, 0, 0]


async def test_the_sweep_never_looks_at_a_change_after_its_start_date(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review round 3, F2(b): a failed change the sweep first reaches after its start date is
    not looked at. A stray of it has charged by then, and its own webhooks report it (F2(c))."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, "Swept Late Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    paystack.refuse["/subscription"] = 400
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    del paystack.refuse["/subscription"]
    assert _record(owner_sql, tenant) == [("failed", None)]
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    )[0]

    def looks() -> int:
        return sum(1 for q in paystack.requests if q.url.path.startswith("/customer/"))

    before = looks()
    await jobs.sweep_once(starts + timedelta(minutes=10))
    assert looks() == before
    assert owner_sql(
        "SELECT checked_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    ) == [(None,)]


async def test_the_sweep_never_ends_a_subscription_another_workspace_holds(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F2: one payer's two workspaces, paid within the same minute. B's change
    to Growth fails and is undone; then A's change to Growth is made, starting within the same
    minute as B's would have. A's new subscription matches B's change by the stray rules, but
    a workspace holds it: the sweep leaves it alone."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Holder A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Undone B Ltd")
    await paid_paystack(client, paystack, b, headers)
    paystack.refuse["/subscription"] = 400
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert _record(owner_sql, b) == [("failed", None)]
    del paystack.refuse["/subscription"]
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((status, held),) = _record(owner_sql, a)
    assert status == "scheduled"
    await jobs.sweep_once(datetime.now(UTC) + timedelta(hours=2))
    looked = [q for q in paystack.requests if q.url.path.startswith("/customer/")]
    assert len(looked) >= 2  # both changes were looked at
    assert paystack.subscriptions[held]["status"] == "active"
    assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, b)
    assert alerts(staff) == []


@pytest.mark.parametrize("unlike", ["made_before", "other_plan", "other_date"])
async def test_a_subscription_unlike_any_change_is_not_taken_for_a_stray(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    unlike: str,
) -> None:
    """Review round 3, F2(c): a subscription no workspace holds is a change's stray only by
    the change's own rules. One made before the change began, on another plan, or starting
    two minutes off the change's date is not: it is left to the event's retries (and finally
    reported), never ended."""
    _, paystack = billing
    tenant, headers = await workspace(client, login, f"Unlike {unlike} Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    customer = paystack.subscriptions[old]["customer"]
    paystack.refuse["/subscription"] = 400
    before = datetime.now(UTC) - timedelta(seconds=5)
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    del paystack.refuse["/subscription"]
    assert change_tasks(owner_sql) == [("failed", "change_undone")]
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    )[0]
    plan = "scale" if unlike == "other_plan" else "growth"
    (code,) = [c for c, p in paystack.plans.items() if p["name"] == f"{plan} month"]
    if unlike == "made_before":
        paystack.clock = before
    if unlike == "other_date":
        starts += timedelta(minutes=2)
    stray = paystack._subscription(customer, paystack.plans[code], starts)
    paystack.clock = None
    answer = await hook(
        client, "paystack", paystack.event("subscription.create", stray["subscription_code"])
    )
    assert answer.status_code == 200
    assert ("paystack", "pending", "unknown", 1) in event_rows(owner_sql)
    assert paystack.subscriptions[stray["subscription_code"]]["status"] == "active"
    assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []


# --- Nit 9-a: the deletion's own workspace only -----------------------------------------------


async def test_a_deletion_that_can_read_every_workspace_ends_only_its_own_change(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
) -> None:
    """Review round 3 (nit 9-a): the deletion reads its workspace's checkouts by its id, not
    by what row-level security shows. In a session that can read every workspace's (the
    scheduler's flag on), deleting one of a payer's two workspaces still keeps no tombstone
    of, and queues no end for, the other's scheduled change."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Deleted Of Two Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Kept Of Two Ltd")
    await paid_paystack(client, paystack, b, headers)
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((status, b_new),) = _record(owner_sql, b)
    assert status == "scheduled" and b_new
    b_rows = {
        str(row[0]) for row in owner_sql("SELECT id FROM billing_checkout WHERE tenant_id = %s", b)
    }
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(a))
        await scheduler_scope(session)
        await billing_service.end_for_deletion(session, uuid.UUID(a), uuid.uuid4())
    kept = {row[0] for row in owner_sql("SELECT ref FROM billing_tombstone")}
    assert b_new not in kept and not (b_rows & kept)
    assert account(owner_sql, a)[2] in kept
    ended = [row[2] for row in tasks(owner_sql) if row[0] == "end_subscription"]
    assert b_new not in ended and account(owner_sql, b)[2] not in ended


# --- Review round 4: one payer's subscriptions renew on the same day, at the same time ----------
#
# Paystack charges at a fixed time of day (the fake: 07:00 UTC, as its documented examples), so
# "a start within a minute" is "the same renewal day": the matching reaches another workspace
# of the same payer (the reviewer's P5 and P6).


async def test_a_second_workspace_bought_on_the_change_day_is_never_taken_for_a_stray(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4, P5: workspace A (payer P) has a change to Growth scheduled for its
    renewal day. P buys Growth for workspace B on the same day of the month: its subscription
    Y first charges on that day at the same time. Y's ``subscription.create`` is read before
    the ``charge.success`` that binds it. Y could still be B's payment's, so it is left for
    that payment to bind (the event is tried again): never ended as A's stray, nothing on A's
    audit, and B keeps its plan."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Stray A Ltd")
    await paid_paystack(client, paystack, a, headers)
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((status, a_new),) = _record(owner_sql, a)
    assert status == "scheduled"
    b = await second_workspace(client, headers, "Stray B Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    paystack.subscribe_on_pay = False
    (charge,) = paystack.pay(ref)
    created = paystack.create_subscription_for(ref)
    y = created["data"]["subscription_code"]
    assert (
        paystack.subscriptions[y]["next_payment_date"]
        == (paystack.subscriptions[a_new]["next_payment_date"])
    )
    assert (await hook(client, "paystack", created)).status_code == 200
    assert paystack.subscriptions[y]["status"] == "active"
    assert ("paystack", "pending", "unknown", 1) in event_rows(owner_sql)
    assert (await hook(client, "paystack", charge)).status_code == 200
    now = datetime.now(UTC)
    for k in range(1, 12):
        await jobs.sweep_once(now + timedelta(minutes=6 * k))  # past the sweep's first look
    assert paystack.subscriptions[y]["status"] == "active"
    assert account(owner_sql, b)[:4] == ("growth", "active", y, False)
    view = await summary(client, b, headers)
    assert (view["plan"], view["cancelAtPeriodEnd"]) == ("growth", False)
    assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, a)
    assert _record(owner_sql, a) == [("scheduled", a_new)]
    assert alerts(staff) == []


async def test_a_retried_change_never_takes_a_subscription_another_workspace_holds(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4, P6: payer P's workspaces A and B renew on the same day. A's change to
    Growth is retried (its first attempt got no answer); meanwhile B's change to Growth is
    made and recorded (Y). A's retry looks for "a subscription this change already made"
    (customer, plan, start, created since A's change began) and finds Y, which B holds: A
    makes its own instead. One subscription each, both charging, and nothing ended."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Held A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Held B Ltd")
    await paid_paystack(client, paystack, b, headers)
    old_a, old_b = account(owner_sql, a)[2], account(owner_sql, b)[2]
    assert (
        paystack.subscriptions[old_a]["next_payment_date"]
        == paystack.subscriptions[old_b]["next_payment_date"]
    )
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((_, y),) = _record(owner_sql, b)
    outcome = await billing_outbox.run_task(
        uuid.UUID(str(task_id)), datetime.now(UTC) + timedelta(minutes=3)
    )
    assert outcome == "scheduled"
    ((status, a_new),) = _record(owner_sql, a)
    assert status == "scheduled" and a_new not in (None, y)
    assert _record(owner_sql, b) == [("scheduled", y)]
    assert paystack.subscriptions[y]["status"] == "active"
    assert paystack.subscriptions[a_new]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert alerts(staff) == []


# --- Review round 4: the round-3 mutants that survived (N2, N3, N4, N6, N7, N8) ---------------


async def test_the_webhook_leaves_a_change_still_being_made_its_own_subscription(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4 (N3): Paystack commits an attempt's create after answering it 503, and
    the new subscription's ``subscription.create`` arrives while the change is still being
    made (its retry not run yet). The subscription is the change's own: the webhook leaves it
    alone (the event is tried again) and the retry takes it as the change. Never ended, and
    one new subscription charging."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Still Starting Ltd"
    )
    late = Late(stripe, paystack)
    http.set_transport(httpx.MockTransport(late.route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "retry"
    made = late.commit()
    assert _record(owner_sql, tenant) == [("starting", None)]
    answer = await hook(client, "paystack", paystack.event("subscription.create", made))
    assert answer.status_code == 200
    assert ("paystack", "pending", "unknown", 1) in event_rows(owner_sql)
    assert paystack.subscriptions[made]["status"] == "active"
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    assert _record(owner_sql, tenant) == [("scheduled", made)]
    assert charging(paystack, old) == [made]
    assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []


async def test_a_subscription_two_alike_changes_could_have_made_is_left_and_reported(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4 (N2, N8): payer P's workspaces A and B renew on the same day and both
    change to Growth. Then a Growth subscription of P's that starts on that day appears, held
    by no workspace and made after both changes began: either change could have made it.
    Neither acts on it, not its webhook and not the sweep (never ended, nothing audited); the
    event is tried again until it is given up, and staff are told."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Alike A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Alike B Ltd")
    await paid_paystack(client, paystack, b, headers)
    old_a, old_b = account(owner_sql, a)[2], account(owner_sql, b)[2]
    customer = paystack.subscriptions[old_a]["customer"]
    assert paystack.subscriptions[old_b]["customer"]["id"] == customer["id"]  # one payer
    for tenant in (a, b):
        r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
        assert r.status_code == 200, r.text
    ((_, a_new),) = _record(owner_sql, a)
    ((_, b_new),) = _record(owner_sql, b)
    assert a_new and b_new and a_new != b_new
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", a
    )[0]
    (code,) = [c for c, p in paystack.plans.items() if p["name"] == "growth month"]
    stray = paystack._subscription(customer, paystack.plans[code], starts)["subscription_code"]
    answer = await hook(client, "paystack", paystack.event("subscription.create", stray))
    assert answer.status_code == 200
    assert ("paystack", "pending", "unknown", 1) in event_rows(owner_sql)
    now = datetime.now(UTC)
    for k in range(1, 13):
        await jobs.sweep_once(now + timedelta(minutes=6 * k))  # the event's retries; the look
    assert paystack.subscriptions[stray]["status"] == "active"
    for tenant, kept in ((a, a_new), (b, b_new)):
        assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, tenant)
        assert _record(owner_sql, tenant) == [("scheduled", kept)]
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert ("paystack", "failed") in [r[:2] for r in event_rows(owner_sql)]
    assert alerts(staff) == ["Cloudoptics billing: an event could not be applied"]


async def test_a_sweep_look_that_gets_no_answer_is_made_again_at_the_next_sweep(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4 (N4): the sweep's look for a recorded change's strays gets no answer
    (Fetch Customer answers 503). The change is not marked as looked at: the next sweep looks
    again, finds the subscription Paystack committed late, and ends it."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Look Again Ltd"
    )
    late = Late(stripe, paystack)
    no_answer = {"left": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/customer/") and no_answer["left"]:
            no_answer["left"] -= 1
            return httpx.Response(503, json={"status": False, "message": "Service unavailable"})
        return await late.route(request)

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "retry"
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    stray = late.commit()
    ((_, kept),) = _record(owner_sql, tenant)
    no_answer["left"] = 1
    await jobs.sweep_once(now + timedelta(hours=2))
    assert no_answer["left"] == 0  # looked, no answer
    assert sorted(charging(paystack, old)) == sorted([kept, stray])
    assert owner_sql(
        "SELECT checked_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    ) == [(None,)]
    await jobs.sweep_once(now + timedelta(hours=2, minutes=6))
    assert charging(paystack, old) == [kept]
    assert "billing.plan_change_duplicate_ended" in audit_actions(owner_sql, tenant)
    assert alerts(staff) == []


async def test_a_change_task_that_cannot_be_closed_tells_staff_to_check_both(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 4 (N6, the round-3 verdict's nit): a change task out of attempts is closed
    by reading the old subscription and looking for the new one (``abandon``). When that
    fails too, staff are told the outcome is not known and to check both subscriptions; never
    the generic "make it in the provider's dashboard" (a change made by hand beside one
    Paystack made charges twice)."""
    _, paystack = billing
    _, _, old, task_id = await _pending_change(client, login, owner_sql, paystack, "Not Closed Ltd")
    owner_sql(
        "UPDATE billing_task SET attempts = %s WHERE id = %s",
        billing_outbox.MAX_ATTEMPTS,
        str(task_id),
    )

    async def broken(*_: Any) -> str:
        raise RuntimeError("no database")

    monkeypatch.setattr(changes, "abandon", broken)
    await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=10))
    assert change_tasks(owner_sql) == [("failed", "gave_up")]
    assert alerts(staff) == [UNKNOWN]
    (text,) = _texts(staff)
    assert "both" in text and "Make it" not in text and "nable" not in text
    assert old in text


async def test_a_change_that_fails_before_keeping_a_start_date_is_not_made(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4 (N7): the change's first read of the old subscription is refused, so no
    start date was kept and no create was ever sent: there is nothing to look for. The old
    plan still renews, so the outcome is "not made" and staff are not told; never "unknown"."""
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, "No Start Ltd")
    await paid_paystack(client, paystack, tenant, headers)
    old = account(owner_sql, tenant)[2]
    refused = {"n": 0}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        read = request.method == "GET" and request.url.path == f"/subscription/{old}"
        if read and not refused["n"]:
            refused["n"] += 1
            return httpx.Response(400, json={"status": False, "message": "Not found"})
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    r = await client.post(f"{base(tenant)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert refused["n"] == 1
    assert change_tasks(owner_sql) == [("failed", "change_not_made")]
    assert _record(owner_sql, tenant) == [("failed", None)]
    assert owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", tenant
    ) == [(None,)]
    assert paystack.subscriptions[old]["status"] == "active"
    assert len(paystack.subscriptions) == 1
    assert alerts(staff) == []


# --- Review round 4: the fixes' own edges (P5 at the sweep, P6 with a payment, the last attempt)


async def test_the_sweep_leaves_a_subscription_a_payment_may_bind_and_looks_again(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4, P5 at the sweep: A's change is scheduled, and a Growth subscription of
    payer P's that starts on A's change day appears while P's checkout for workspace B is
    still open (its payer not known until it is paid). The sweep's look leaves it, since B's
    payment may yet bind it, and is not marked as made. Once B's checkout has lapsed unpaid,
    the next sweep looks again and ends it as A's stray."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Waits A Ltd")
    await paid_paystack(client, paystack, a, headers)
    old = account(owner_sql, a)[2]
    customer = paystack.subscriptions[old]["customer"]
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((_, kept),) = _record(owner_sql, a)
    b = await second_workspace(client, headers, "Waits B Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    now = datetime.now(UTC)
    owner_sql(
        "UPDATE billing_checkout SET expires_at = %s WHERE id = %s",
        now + timedelta(hours=3),
        started["checkoutId"],
    )
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", a
    )[0]
    (code,) = [c for c, p in paystack.plans.items() if p["name"] == "growth month"]
    stray = paystack._subscription(customer, paystack.plans[code], starts)["subscription_code"]
    await jobs.sweep_once(now + timedelta(hours=2))
    assert sorted(charging(paystack, old)) == sorted([kept, stray])
    assert owner_sql(
        "SELECT checked_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", a
    ) == [(None,)]
    owner_sql("UPDATE billing_checkout SET status = 'expired' WHERE id = %s", started["checkoutId"])
    await jobs.sweep_once(now + timedelta(hours=2, minutes=6))
    assert charging(paystack, old) == [kept]
    assert "billing.plan_change_duplicate_ended" in audit_actions(owner_sql, a)
    assert _record(owner_sql, a) == [("scheduled", kept)]
    assert alerts(staff) == []


async def test_a_retried_change_never_takes_a_subscription_a_payment_may_still_bind(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4, P6 with P5: A's change to Growth is retried while payer P has paid for
    Growth in a new workspace B, and the subscription that payment made (Y, due the same day)
    is not bound yet. A's retry finds Y by its reuse rules but a payment may still bind it:
    A makes its own, leaves Y alone, and B's payment then binds Y."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Binds A Ltd")
    await paid_paystack(client, paystack, a, headers)
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    b = await second_workspace(client, headers, "Binds B Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    paystack.subscribe_on_pay = False
    (charge,) = paystack.pay(ref)
    created = paystack.create_subscription_for(ref)
    y = created["data"]["subscription_code"]
    outcome = await billing_outbox.run_task(
        uuid.UUID(str(task_id)), datetime.now(UTC) + timedelta(minutes=3)
    )
    assert outcome == "scheduled"
    ((_, a_new),) = _record(owner_sql, a)
    assert a_new not in (None, y)
    assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, b)[:4] == ("growth", "active", y, False)
    assert paystack.subscriptions[y]["status"] == "active"
    assert paystack.subscriptions[a_new]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert alerts(staff) == []


async def test_a_last_attempt_never_adopts_a_subscription_another_workspace_holds(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 4, P6 on the last attempt: payer P's workspaces A and B renew on the same
    day; B's change to Growth is recorded (Y). A's last attempt disables A's plan, passes Y
    over, and then neither its create nor the enable that would undo it is answered. Its look
    before the outcome finds Y, which B holds: it is not taken as A's change. A's plan will
    end, and staff are told so."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Last Held A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Last Held B Ltd")
    await paid_paystack(client, paystack, b, headers)
    old_a = account(owner_sql, a)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((_, y),) = _record(owner_sql, b)
    _last_attempt_next(owner_sql, uuid.UUID(str(task_id)))
    paystack.fail_once["/subscription"] = 1
    paystack.fail_once["/subscription/enable"] = 1
    outcome = await billing_outbox.run_task(
        uuid.UUID(str(task_id)), datetime.now(UTC) + timedelta(minutes=3)
    )
    assert outcome == "change_not_undone"
    assert _record(owner_sql, a) == [("failed", None)]
    assert _record(owner_sql, b) == [("scheduled", y)]
    assert paystack.subscriptions[old_a]["status"] == "non-renewing"
    assert paystack.subscriptions[y]["status"] == "active"
    assert "billing.plan_change_adopted_late" not in audit_actions(owner_sql, a)
    assert alerts(staff) == [NOT_UNDONE]


# --- Review round 5: an unanswered look after a reuse; a deleted workspace's strays; R4-2 -------


@pytest.mark.parametrize("look", ["no_answer", "answered_without_it"])
async def test_a_retried_change_never_takes_a_payments_subscription_it_could_not_check(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    look: str,
) -> None:
    """Review round 5, R5-a: A's change to Growth is retried while payer P has paid for Growth
    in workspace B and the subscription that payment made (Y) is not bound yet. The retry's
    reuse finds Y, but whether a payment may still bind Y is not known: the look that would
    say so gets no answer (Fetch Customer answers 503 once), or answers without Y. Y is never
    taken. With no answer the attempt is tried again later and makes nothing meanwhile; with an
    answer that lacks Y, Y is passed over and A makes its own. B's payment then binds Y."""
    stripe, paystack = billing
    a, headers = await workspace(client, login, f"Unchecked A {look} Ltd")
    await paid_paystack(client, paystack, a, headers)
    old = account(owner_sql, a)[2]
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    task_id = uuid.UUID(str(task_id))
    b = await second_workspace(client, headers, f"Unchecked B {look} Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    paystack.subscribe_on_pay = False
    (charge,) = paystack.pay(ref)
    created = paystack.create_subscription_for(ref)
    y = created["data"]["subscription_code"]
    seen = {"customer": 0, "hide": True}  # Y left out of the look, during A's attempt only

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if request.method == "GET" and request.url.path.startswith("/customer/"):
            seen["customer"] += 1
            if look == "no_answer" and seen["customer"] == 1:
                return httpx.Response(503, json={"status": False, "message": "Unavailable"})
        answer = paystack.handle(request)
        if (
            look == "answered_without_it"
            and seen["hide"]
            and seen["customer"]
            and _is_list(request)
        ):
            body = answer.json()
            body["data"] = [s for s in body["data"] if s.get("subscription_code") != y]
            return httpx.Response(200, json=body)
        return answer

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    outcome = await billing_outbox.run_task(task_id, now + timedelta(minutes=3))
    assert seen["customer"] >= 1  # the look was made
    if look == "no_answer":
        assert outcome == "retry"
        assert _record(owner_sql, a) == [("starting", None)]
        assert set(paystack.subscriptions) == {old, y}  # nothing made meanwhile
    else:
        assert outcome == "scheduled"
    assert all(sub != y for _, sub in _record(owner_sql, a))
    seen["hide"] = False
    assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, b)[:4] == ("growth", "active", y, False)
    if look == "no_answer":
        assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "scheduled"
    ((status, a_new),) = _record(owner_sql, a)
    assert status == "scheduled" and a_new not in (None, y)
    assert paystack.subscriptions[y]["status"] == "active"
    assert paystack.subscriptions[a_new]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert alerts(staff) == []


async def test_a_deleted_workspaces_change_ends_every_subscription_it_made(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 5, R5-b (a regression from round 4): the workspace is deleted while its
    change's calls are made, and Paystack made two subscriptions for the change (an earlier
    create committed late, then the one answered). The change record went with the workspace,
    so no change is alike to either any more: both are the change's own, and both keep a
    tombstone and are ended. None is left to charge the deleted workspace's payer."""
    stripe, paystack = billing
    tenant, headers = await workspace(client, login, "Deleted Twice Ltd")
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
        json={"confirmName": "Deleted Twice Ltd"},
        headers=headers,
    )
    assert r.status_code == 202, r.text
    monkeypatch.setattr(get_settings(), "billing_enabled", True)
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if _is_create(request):
            paystack.handle(request)  # an earlier create Paystack committed late
            answer = paystack.handle(request)
            entered.set()
            await gate.wait()  # made at Paystack; the answer comes after the deletion
            return answer
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    run = asyncio.create_task(
        billing_outbox.run_task(task_id, datetime.now(UTC) + timedelta(minutes=3))
    )
    await asyncio.wait_for(entered.wait(), timeout=30)
    deletion = await _delete_now(owner_sql, tenant)
    gate.set()
    assert await run == "no_workspace_ended"
    new = [code for code in paystack.subscriptions if code != old]
    assert len(new) == 2
    assert {paystack.subscriptions[code]["status"] for code in new} == {"non-renewing"}
    assert charging(paystack, old) == []
    kept = owner_sql("SELECT provider, kind, ref, deletion_id::text FROM billing_tombstone")
    ended = tasks(owner_sql)
    for code in new:
        assert ("paystack", "subscription", code, deletion) in kept
        assert ("end_subscription", "paystack", code, "workspace_deleted", "done") in ended


async def test_a_failed_change_leaves_a_subscription_alike_to_another_change(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 5 (the verifier's R4-2): payer P's workspaces A and B renew on the same
    day. B's change to Growth is recorded. A's change to Growth is refused and undone, and as
    the old plan is enabled again a Growth subscription X of P's, due that day, appears that no
    workspace holds. A's look before the outcome finds X while A's plan renews; X is alike to
    B's change too, so A's failed change does not end it (two alike act on neither)."""
    stripe, paystack = billing
    a, headers = await workspace(client, login, "Failed Alike A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Failed Alike B Ltd")
    await paid_paystack(client, paystack, b, headers)
    old_a = account(owner_sql, a)[2]
    customer = paystack.subscriptions[old_a]["customer"]
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((_, b_new),) = _record(owner_sql, b)
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", b
    )[0]
    (code,) = [c for c, p in paystack.plans.items() if p["name"] == "growth month"]
    made: dict[str, str] = {}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if request.method == "POST" and request.url.path == "/subscription/enable":
            sub = paystack._subscription(customer, paystack.plans[code], starts)
            made["x"] = sub["subscription_code"]
        return answer

    http.set_transport(httpx.MockTransport(route))
    paystack.refuse["/subscription"] = 400
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    del paystack.refuse["/subscription"]
    x = made["x"]
    assert sorted(change_tasks(owner_sql)) == [("done", "scheduled"), ("failed", "change_undone")]
    assert _record(owner_sql, a) == [("failed", None)]
    assert paystack.subscriptions[old_a]["status"] == "active"
    assert paystack.subscriptions[x]["status"] == "active"
    assert paystack.subscriptions[b_new]["status"] == "active"
    assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, a)
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert alerts(staff) == []


# --- Review round 6 (31 Dec 2026) -----------------------------------------------------------


@pytest.mark.parametrize("end", ["done", "waiting"])
async def test_a_payment_never_binds_what_a_deleted_workspaces_change_made(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """Review round 6, R6-c (the reviewer's Q3, made deterministic). Payer P: workspace A's
    change to Growth is being made when A is deleted, and P has just paid for Growth in a new
    workspace B. Paystack makes A's create between B's charge and its own create of Y, the
    subscription B's payment made: the fake's clock stamps the three a second apart, so the
    order never rests on a same-second tie. A's deletion ends what A's change made, keeps its
    tombstone and leaves Y to B's payment (the reviewer's Q3[False]). B's payment then binds
    Y, never A's, whether A's end is done (``non-renewing``) or still owed (Paystack did not
    answer the disable: A's is ``active``, but tombstoned). The owed end is still made."""
    stripe, paystack = billing
    name = f"Bound A {end} Ltd"
    a, headers, _old, task_id = await _pending_change(client, login, owner_sql, paystack, name)
    b = await second_workspace(client, headers, f"Bound B {end} Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    clock = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    paystack.subscribe_on_pay = False
    paystack.clock = clock
    (charge,) = paystack.pay(ref)  # B's charge
    paystack.clock = clock + timedelta(seconds=2)
    created = paystack.create_subscription_for(ref)  # Paystack's own create of Y
    y = created["data"]["subscription_code"]
    paystack.clock = clock + timedelta(seconds=1)  # A's create: between the two
    monkeypatch.setattr(get_settings(), "billing_enabled", False)
    r = await client.post(f"/v1/tenants/{a}/deletion", json={"confirmName": name}, headers=headers)
    assert r.status_code == 202, r.text
    monkeypatch.setattr(get_settings(), "billing_enabled", True)
    gate, entered = asyncio.Event(), asyncio.Event()
    made: list[str] = []
    state = {"refuse_end": end == "waiting"}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if _is_create(request):
            answer = paystack.handle(request)
            made.append(answer.json()["data"]["subscription_code"])
            entered.set()
            await gate.wait()  # made at Paystack; the answer comes after the deletion
            return answer
        if (
            state["refuse_end"]
            and request.method == "POST"
            and request.url.path == "/subscription/disable"
            and json.loads(request.content).get("code") in made
        ):
            return httpx.Response(503, json={"status": False, "message": "Service unavailable"})
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    run = asyncio.create_task(billing_outbox.run_task(task_id, now + timedelta(minutes=3)))
    await asyncio.wait_for(entered.wait(), timeout=30)
    await _delete_now(owner_sql, a)
    gate.set()
    assert await run == "no_workspace_ended"
    paystack.clock = None
    (a_made,) = made
    assert paystack.subscriptions[a_made]["createdAt"] < paystack.subscriptions[y]["createdAt"]
    kept = owner_sql("SELECT ref FROM billing_tombstone WHERE kind = 'subscription'")
    assert (a_made,) in kept and (y,) not in kept
    assert paystack.subscriptions[y]["status"] == "active"  # left to B's payment
    assert paystack.subscriptions[a_made]["status"] == (
        "non-renewing" if end == "done" else "active"
    )
    assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, b) == ("growth", "active", y, False)
    state["refuse_end"] = False
    await billing_outbox.sweep(now + timedelta(minutes=10))
    assert paystack.subscriptions[a_made]["status"] == "non-renewing"
    assert paystack.subscriptions[y]["status"] == "active"
    assert account(owner_sql, b) == ("growth", "active", y, False)
    assert ("end_subscription", "paystack", y) not in [t[:3] for t in tasks(owner_sql)]


async def test_a_payment_never_binds_a_subscription_our_side_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 6, R6-c: payer P pays for Growth in workspace B. Before Paystack makes Y for
    that payment, a Growth subscription Z of P's, due on the same day and held by no workspace,
    was ended by our side (a change's duplicate: its ``end_subscription`` task ran, and
    Paystack's Disable left it ``non-renewing``; no tombstone). Z is older than Y, so it is
    named first; B binds Y, never Z, whose plan would end at its first period end (review
    round 7: our records say we ended Z, not its status)."""
    _stripe, paystack = billing
    a, headers = await workspace(client, login, "Ended Z A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Ended Z B Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    clock = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    paystack.subscribe_on_pay = False
    paystack.clock = clock
    (charge,) = paystack.pay(ref)
    tx = paystack.transactions[ref]
    paystack.clock = clock + timedelta(seconds=1)
    due = fake_paystack.next_payment(clock, "monthly")
    z = paystack._subscription(tx["customer"], tx["plan_object"], due)["subscription_code"]
    await _ended_here(z)
    assert ("end_subscription", "paystack", z, "duplicate_change", "done") in tasks(owner_sql)
    paystack.clock = clock + timedelta(seconds=2)
    created = paystack.create_subscription_for(ref)
    y = created["data"]["subscription_code"]
    paystack.clock = None
    assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, b) == ("growth", "active", y, False)
    assert paystack.subscriptions[z]["status"] == "non-renewing"
    assert alerts(staff) == []


@pytest.mark.parametrize("ended_by", ["payer", "us"])
async def test_a_deleted_workspaces_late_payment_ends_its_own_never_a_later_purchase(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    ended_by: str,
) -> None:
    """Review round 6, why R6-c's rule is applied when binding, not when listing: payer P pays
    for Growth in workspace A, and A is deleted before that payment is applied; P then cancels
    Y_A, the subscription it made, on Paystack's page (``non-renewing``), or our side ends it
    (an ``end_subscription`` task; review round 8, the reviewer's B1). P buys Growth in
    workspace B a second later (Y_B, not bound yet). A's payment is then applied: it names Y_A
    first, as its own, and ends it (nothing left to end) with staff told to refund. Passing Y_A
    over as ended would name Y_B next, and end B's purchase."""
    _stripe, paystack = billing
    name = f"Late Paid A {ended_by} Ltd"
    a, headers = await workspace(client, login, name)
    b = await second_workspace(client, headers, f"Late Paid B {ended_by} Ltd")
    started_a = await checkout(client, a, headers, plan="growth", currency="NGN")
    ref_a = f"co-{started_a['checkoutId']}"
    clock = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    paystack.subscribe_on_pay = False
    paystack.clock = clock
    (charge_a,) = paystack.pay(ref_a)
    paystack.clock = clock + timedelta(seconds=1)
    y_a = paystack.create_subscription_for(ref_a)["data"]["subscription_code"]
    monkeypatch.setattr(get_settings(), "billing_enabled", False)
    r = await client.post(f"/v1/tenants/{a}/deletion", json={"confirmName": name}, headers=headers)
    assert r.status_code == 202, r.text
    monkeypatch.setattr(get_settings(), "billing_enabled", True)
    await _delete_now(owner_sql, a)
    if ended_by == "payer":
        paystack.subscriptions[y_a]["status"] = "non-renewing"  # P cancelled it
    else:
        await _ended_here(y_a)
        assert paystack.subscriptions[y_a]["status"] == "non-renewing"
    started_b = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref_b = f"co-{started_b['checkoutId']}"
    paystack.clock = clock + timedelta(seconds=2)
    (charge_b,) = paystack.pay(ref_b)
    paystack.clock = clock + timedelta(seconds=3)
    created_b = paystack.create_subscription_for(ref_b)
    y_b = created_b["data"]["subscription_code"]
    paystack.clock = None
    assert (await hook(client, "paystack", charge_a)).status_code == 200
    assert paystack.subscriptions[y_b]["status"] == "active"
    kept = owner_sql("SELECT ref FROM billing_tombstone WHERE kind = 'subscription'")
    assert (y_a,) in kept and (y_b,) not in kept
    assert alerts(staff) == ["Cloudoptics billing: a payment for a deleted workspace"]
    assert (await hook(client, "paystack", charge_b)).status_code == 200
    assert (await hook(client, "paystack", created_b)).status_code == 200
    assert account(owner_sql, b) == ("growth", "active", y_b, False)


async def test_a_deleted_workspaces_change_leaves_a_subscription_another_change_made(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 6 (the reviewer's R6-1 mutant survived every suite): payer P's workspaces
    A and B renew on the same day, and both change to Growth. B's create was answered 503 and
    B's change waits for its retry; Paystack commits it (X) while A's change is being made, and
    A is deleted meanwhile. A's record went with A, so only B's change is like X: A's deletion
    ends what A made and leaves X, and B's retry takes X as its change. Ending X would leave
    B's plan change without its subscription."""
    stripe, paystack = billing
    name = "Other Change A Ltd"
    a, headers, _old_a, a_task = await _pending_change(client, login, owner_sql, paystack, name)
    b = await second_workspace(client, headers, "Other Change B Ltd")
    await paid_paystack(client, paystack, b, headers)
    late = Late(stripe, paystack)
    http.set_transport(httpx.MockTransport(late.route))
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    assert _record(owner_sql, b) == [("starting", None)] and late.held is not None
    (b_task,) = owner_sql(
        "SELECT id FROM billing_task WHERE kind = 'change_plan' AND checkout_id = "
        "(SELECT id FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s)",
        b,
    )[0]
    monkeypatch.setattr(get_settings(), "billing_enabled", False)
    r = await client.post(f"/v1/tenants/{a}/deletion", json={"confirmName": name}, headers=headers)
    assert r.status_code == 202, r.text
    monkeypatch.setattr(get_settings(), "billing_enabled", True)
    gate, entered = asyncio.Event(), asyncio.Event()
    made: dict[str, str] = {}

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if _is_create(request):
            made["x"] = late.commit()  # B's earlier create, committed late
            answer = paystack.handle(request)
            made["a"] = answer.json()["data"]["subscription_code"]
            entered.set()
            await gate.wait()  # made at Paystack; the answer comes after the deletion
            return answer
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    run = asyncio.create_task(billing_outbox.run_task(a_task, now + timedelta(minutes=3)))
    await asyncio.wait_for(entered.wait(), timeout=30)
    await _delete_now(owner_sql, a)
    gate.set()
    assert await run == "no_workspace_ended"
    x, a_new = made["x"], made["a"]
    kept = owner_sql("SELECT ref FROM billing_tombstone WHERE kind = 'subscription'")
    assert (a_new,) in kept and (x,) not in kept
    assert paystack.subscriptions[a_new]["status"] == "non-renewing"
    assert paystack.subscriptions[x]["status"] == "active"
    assert not [t for t in tasks(owner_sql) if t[0] == "end_subscription" and t[2] == x]
    assert await billing_outbox.run_task(uuid.UUID(str(b_task)), now + timedelta(minutes=6)) == (
        "scheduled"
    )
    assert _record(owner_sql, b) == [("scheduled", x)]
    assert paystack.subscriptions[x]["status"] == "active"
    assert alerts(staff) == []


async def test_a_look_that_never_answers_is_bounded_and_ends_in_change_unknown(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 6 (the reviewer's Q1; it kills their R6-2): A's change reuses Y, P's new
    purchase in workspace B, and the look that would say whether a payment may still bind Y
    never answers (Fetch Customer answers 503 every time). Each attempt makes nothing and is
    tried again, up to ``MAX_ATTEMPTS``; the last one's look gets no answer either, so the
    outcome is ``change_unknown``: the record is closed, staff get one email, and nothing new
    was made. B's payment still binds Y."""
    stripe, paystack = billing
    a, headers, old, task_id = await _pending_change(client, login, owner_sql, paystack, "Q1 A Ltd")
    customer = owner_sql("SELECT customer_ref FROM billing_account WHERE tenant_id = %s", a)[0][0]
    b = await second_workspace(client, headers, "Q1 B Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    paystack.subscribe_on_pay = False
    (charge,) = paystack.pay(ref)
    created = paystack.create_subscription_for(ref)
    y = created["data"]["subscription_code"]

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if request.method == "GET" and request.url.path == f"/customer/{customer}":
            return httpx.Response(503, json={"status": False, "message": "Unavailable"})
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    outcomes = []
    for k in range(1, billing_outbox.MAX_ATTEMPTS + 2):
        outcomes.append(await billing_outbox.run_task(task_id, now + timedelta(minutes=6 * k)))
        if outcomes[-1] != "retry":
            break
    assert outcomes == ["retry"] * (billing_outbox.MAX_ATTEMPTS - 2) + ["change_unknown"]
    assert owner_sql("SELECT attempts, status FROM billing_task WHERE id = %s", str(task_id)) == [
        (billing_outbox.MAX_ATTEMPTS, "failed")
    ]
    assert await billing_outbox.run_task(task_id, now + timedelta(days=1)) == "not_pending"
    assert alerts(staff) == [UNKNOWN]
    assert _record(owner_sql, a) == [("failed", None)]
    assert set(paystack.subscriptions) == {old, y}  # nothing new made
    assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, b)[:3] == ("growth", "active", y)


async def test_after_one_passed_over_an_unanswered_look_is_tried_again_not_passed_over(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review round 6 (the reviewer's R6-3, which no test reached): A's retried change first
    reuses Y, which B's change holds, and passes it over; it then reuses Z, workspace C's new
    purchase waiting for its payment, and the look that says whether Z is A's to take gets no
    answer. That is unknown, as for the first one (review round 5, R5-a): the attempt makes
    nothing and is tried again, never "passed over" (which would make another subscription
    while Z might be this change's own). The next attempt, answered, passes both over and
    makes A's own."""
    _, paystack = billing
    a, headers = await workspace(client, login, "Twice A Ltd")
    await paid_paystack(client, paystack, a, headers)
    b = await second_workspace(client, headers, "Twice B Ltd")
    await paid_paystack(client, paystack, b, headers)
    c = await second_workspace(client, headers, "Twice C Ltd")
    paystack.fail_once["/subscription/disable"] = 1
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    (task_id,) = owner_sql("SELECT id FROM billing_task WHERE kind = 'change_plan'")[0]
    clock = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    paystack.clock = clock  # Y, then Z a second later: the reuse order is fixed
    r = await client.post(f"{base(b)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((_, y),) = _record(owner_sql, b)
    paystack.clock = clock + timedelta(seconds=1)
    started = await checkout(client, c, headers, plan="growth", currency="NGN")
    paystack.subscribe_on_pay = False
    paystack.pay(f"co-{started['checkoutId']}")
    z = paystack.create_subscription_for(f"co-{started['checkoutId']}")["data"]["subscription_code"]
    paystack.clock = None
    before = set(paystack.subscriptions)

    looks = 0
    real_look = changes._look

    async def look(*args: Any, **kwargs: Any) -> Any:
        nonlocal looks
        looks += 1
        if looks == 2:  # the look after Y was passed over and Z reused
            return None
        return await real_look(*args, **kwargs)

    monkeypatch.setattr(changes, "_look", look)
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(uuid.UUID(str(task_id)), now + timedelta(minutes=3)) == (
        "retry"
    )
    assert looks == 2
    assert set(paystack.subscriptions) == before  # nothing made
    assert _record(owner_sql, a) == [("starting", None)]
    outcome = await billing_outbox.run_task(uuid.UUID(str(task_id)), now + timedelta(minutes=9))
    assert outcome == "scheduled"
    ((status, a_new),) = _record(owner_sql, a)
    assert status == "scheduled" and a_new not in (None, y, z)
    assert set(paystack.subscriptions) == before | {a_new}
    assert _record(owner_sql, b) == [("scheduled", y)]
    assert paystack.subscriptions[z]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert alerts(staff) == []


async def test_a_payer_listed_past_the_pages_read_is_unknown_and_never_charged_twice(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 6, R6-b (the reviewer's Q2c[False]): the payer has 200 earlier
    subscriptions, so their list runs past the four pages of 50 read (Paystack documents no
    order; the fake lists oldest first). Read to the fourth page, a create whose answer was lost
    would be missed and a second one made: two would charge at the start date and nobody would
    be told. The list not read to its last page is unknown: nothing is made, the change is tried
    again, and its last attempt ends in ``change_unknown`` with one staff email."""
    stripe, paystack = billing
    a, _, old, task_id = await _pending_change(client, login, owner_sql, paystack, "Long List Ltd")
    for i in range(200):
        sub = dict(paystack.subscriptions[old], status="complete", id=100000 + i)
        sub["subscription_code"] = f"SUB_older{i:05d}"
        paystack.subscriptions[sub["subscription_code"]] = sub
    lost: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if _is_create(request) and not lost:
            lost.append(answer.json()["data"]["subscription_code"])
            return httpx.Response(500, json={"status": False, "message": "An error occurred"})
        return answer

    http.set_transport(httpx.MockTransport(route))
    now = datetime.now(UTC)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=3)) == "retry"
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=7)) == "retry"
    assert lost == [] and charging(paystack, old) == []  # nothing made while unknown
    assert _record(owner_sql, a) == [("starting", None)]
    _last_attempt_next(owner_sql, task_id)
    assert await billing_outbox.run_task(task_id, now + timedelta(minutes=11)) == "change_unknown"
    assert alerts(staff) == [UNKNOWN]
    assert _record(owner_sql, a) == [("failed", None)]
    assert charging(paystack, old) == []
    assert paystack.subscriptions[old]["status"] == "non-renewing"  # never enabled while unknown


# --- RB-26: the runbook's queries, run as written (review round 6, R6-a) ----------------------

RUNBOOK = Path(__file__).resolve().parents[3] / "docs" / "11g_runbooks_and_operational_readiness.md"
_PLACEHOLDER = re.compile(r"'<([a-z ]+)>'")


def rb26_queries() -> dict[str, str]:
    """RB-26's queries, by their label (``R1``...), from the runbook's one ``sql`` block."""
    text = RUNBOOK.read_text(encoding="utf-8")
    section = re.split(r"\n#{2,3} ", text.split("### RB-26:", 1)[1], maxsplit=1)[0]
    (block,) = re.findall(r"```sql\n(.*?)```", section, flags=re.S)
    found: dict[str, str] = {}
    for statement in block.split(";"):
        label = re.search(r"^-- (R\d)\.", statement, flags=re.M)
        if label:
            found[label.group(1)] = statement.strip()
    return found


def rb26(owner_sql: Any, label: str, **values: str) -> list[tuple[Any, ...]]:
    """Run one of RB-26's queries as staff would, each ``'<name>'`` given its value."""
    statement = rb26_queries()[label]
    names = [m.replace(" ", "_") for m in _PLACEHOLDER.findall(statement)]
    return owner_sql(_PLACEHOLDER.sub("%s", statement), *(values[n] for n in names))


def test_rb26_has_its_three_queries_with_only_known_placeholders() -> None:
    queries = rb26_queries()
    assert sorted(queries) == ["R1", "R2", "R3"]
    for statement in queries.values():
        assert set(_PLACEHOLDER.findall(statement)) <= {
            "customer code",
            "plan code",
            "subscription code",
        }


@pytest.mark.parametrize("paid", [True, False])
async def test_rb26_shows_a_payment_still_waiting_for_its_subscription(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    paid: bool,
) -> None:
    """Review round 6, R6-a (the reviewer's RB-26 probe): payer P is on a plan in workspace A
    and has just bought Growth in a new workspace B, which has no plan, so no account names P
    there. Paystack made Y for that payment and its ``subscription.create`` names Y, held by
    no workspace. RB-26's queries, run as written, must show B's checkout: paid by P and
    waiting for its subscription, or still open (its payer not known until it is paid). Either
    means "do not end Y". Once B's payment binds Y, R3 names B as Y's holder."""
    _stripe, paystack = billing
    a, headers = await workspace(client, login, f"RB26 A {paid} Ltd")
    await paid_paystack(client, paystack, a, headers)
    customer = owner_sql("SELECT customer_ref FROM billing_account WHERE tenant_id = %s", a)[0][0]
    b = await second_workspace(client, headers, f"RB26 B {paid} Ltd")
    started = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    paystack.subscribe_on_pay = False
    (charge,) = paystack.pay(ref)
    if paid:
        assert (await hook(client, "paystack", charge)).status_code == 200  # waits for Y
    created = paystack.create_subscription_for(ref)
    y = created["data"]["subscription_code"]
    plan = paystack.subscriptions[y]["plan"]["plan_code"]
    values = {"customer_code": customer, "plan_code": plan, "subscription_code": y}
    workspaces = {str(row[0]) for row in rb26(owner_sql, "R1", **values)}
    assert workspaces == {a}  # B has no plan yet: its payment is found by R2, not R1
    shown = [
        (str(row[0]), str(row[1]), row[2], row[3], row[4], row[5])
        for row in rb26(owner_sql, "R2", **values)
    ]
    payer = customer if paid else None
    status = "paid" if paid else "open"
    assert (b, started["checkoutId"], "checkout", status, payer, None) in shown, shown
    assert rb26(owner_sql, "R3", **values) == []  # held by no workspace yet
    if paid:
        await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=3))  # the charge, again
    else:
        assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, b)[:3] == ("growth", "active", y)
    held = rb26(owner_sql, "R3", **values)
    assert ("account", b) in [(row[0], row[1]) for row in held]


# --- Review round 7: what our side ended is our records', never a status ----------------------


async def _ended_here(ref: str, reason: str = "duplicate_change") -> None:
    """Our side ends ``ref`` as the code does: an ``end_subscription`` task, written in a
    transaction and run after its commit (Paystack's Disable leaves it ``non-renewing``)."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        await billing_outbox.enqueue(session, "end_subscription", "paystack", ref, reason)
        queued = billing_outbox.take(session)
    await billing_outbox.kick(queued)


def _cancelled_by_payer(paystack: Any, ref: str) -> None:
    """The payer cancels ``ref`` on Paystack's hosted management page ("add a new card, or
    cancel their subscription", Subscriptions, read 31 Dec 2026): ``non-renewing`` at Paystack,
    and nothing here."""
    paystack.subscriptions[ref]["status"] = "non-renewing"


@pytest.mark.parametrize("later_purchase", [False, True])
async def test_a_payment_whose_subscription_the_payer_cancelled_still_binds_it(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    later_purchase: bool,
) -> None:
    """Review round 7, R7-1 (the reviewer's Q7): payer P buys Growth in a new workspace A;
    Paystack makes Y_A; P cancels Y_A on Paystack's page before A's payment is applied here.
    With ``later_purchase``, P buys Growth in workspace B a second later (Y_B). ``non-renewing``
    is not "our side ended it": A binds Y_A, its plan ending at the period end, and never Y_B;
    B binds Y_B. No alert."""
    _stripe, paystack = billing
    a, headers = await workspace(client, login, f"Payer Cancel A {later_purchase} Ltd")
    started_a = await checkout(client, a, headers, plan="growth", currency="NGN")
    ref_a = f"co-{started_a['checkoutId']}"
    clock = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    paystack.subscribe_on_pay = False
    paystack.clock = clock
    (charge_a,) = paystack.pay(ref_a)
    paystack.clock = clock + timedelta(seconds=1)
    created_a = paystack.create_subscription_for(ref_a)
    y_a = created_a["data"]["subscription_code"]
    _cancelled_by_payer(paystack, y_a)
    if later_purchase:
        b = await second_workspace(client, headers, "Payer Cancel B Ltd")
        started_b = await checkout(client, b, headers, plan="growth", currency="NGN")
        ref_b = f"co-{started_b['checkoutId']}"
        paystack.clock = clock + timedelta(seconds=2)
        (charge_b,) = paystack.pay(ref_b)
        paystack.clock = clock + timedelta(seconds=3)
        created_b = paystack.create_subscription_for(ref_b)
        y_b = created_b["data"]["subscription_code"]
    paystack.clock = None
    assert (await hook(client, "paystack", charge_a)).status_code == 200
    assert (await hook(client, "paystack", created_a)).status_code == 200
    assert account(owner_sql, a) == ("growth", "active", y_a, True)
    if later_purchase:
        assert (await hook(client, "paystack", charge_b)).status_code == 200
        assert (await hook(client, "paystack", created_b)).status_code == 200
        assert account(owner_sql, b) == ("growth", "active", y_b, False)
        assert paystack.subscriptions[y_b]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription"] == []
    assert alerts(staff) == []


@pytest.mark.parametrize("ended_by", ["payer", "us"])
@pytest.mark.parametrize("path", ["amount", "refused_first", "lapsed"])
async def test_a_refused_payment_ends_its_own_subscription_never_a_later_purchase(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    path: str,
    ended_by: str,
) -> None:
    """Review round 7, R7-1 (the reviewer's Q9, and their B2): workspace A's payment is
    refused, so the subscription it made, Y_A, is ended (``_stop``). Before that, Y_A was
    already ended, by the payer on Paystack's page or by our side (an ``end_subscription``
    task), and P bought Growth in workspace B a second after A's payment (Y_B). The refusal
    names Y_A, the payment's own, by the deletion path's rule (ending it again does nothing),
    never Y_B: B's purchase stays and binds B.

    ``path``: ``amount``, a payment of another amount, applied once Y_A exists;
    ``refused_first``, the same refused before Y_A existed and its event tried again after;
    ``lapsed``, a checkout that lapsed here paid after A's other plan went live."""
    _stripe, paystack = billing
    a, headers = await workspace(client, login, f"Own End A {path} {ended_by} Ltd")
    started_a = await checkout(client, a, headers, plan="growth", currency="NGN")
    ref_a = f"co-{started_a['checkoutId']}"
    pay: dict[str, int] = {}
    if path == "lapsed":
        owner_sql(
            "UPDATE billing_checkout SET expires_at = now() - interval '1 second' "
            "WHERE tenant_id = %s",
            a,
        )
        await jobs.sweep_once(datetime.now(UTC))
        await paid_paystack(client, paystack, a, headers)  # A's other plan: Starter, live
    else:
        pay["amount"] = paystack.transactions[ref_a]["amount"] - 100
    clock = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=2)
    paystack.subscribe_on_pay = False
    paystack.clock = clock
    (charge_a,) = paystack.pay(ref_a, **pay)
    paystack.clock = None
    if path == "refused_first":
        assert (await hook(client, "paystack", charge_a)).status_code == 200
        assert owner_sql(
            "SELECT status, subscription_ref FROM billing_checkout WHERE id = %s",
            started_a["checkoutId"],
        ) == [("refused", None)]
    paystack.clock = clock + timedelta(seconds=1)
    y_a = paystack.create_subscription_for(ref_a)["data"]["subscription_code"]
    paystack.clock = None
    if ended_by == "payer":
        _cancelled_by_payer(paystack, y_a)
    else:
        await _ended_here(y_a)
        assert ("end_subscription", "paystack", y_a, "duplicate_change", "done") in tasks(owner_sql)
    assert paystack.subscriptions[y_a]["status"] == "non-renewing"
    b = await second_workspace(client, headers, f"Own End B {path} {ended_by} Ltd")
    started_b = await checkout(client, b, headers, plan="growth", currency="NGN")
    ref_b = f"co-{started_b['checkoutId']}"
    paystack.clock = clock + timedelta(seconds=2)
    (charge_b,) = paystack.pay(ref_b)
    paystack.clock = clock + timedelta(seconds=3)
    created_b = paystack.create_subscription_for(ref_b)
    y_b = created_b["data"]["subscription_code"]
    paystack.clock = None
    if path == "refused_first":
        await jobs.sweep_once(datetime.now(UTC) + timedelta(minutes=3))  # A's charge, again
    else:
        assert (await hook(client, "paystack", charge_a)).status_code == 200
    reason = "second_subscription" if path == "lapsed" else "amount_mismatch"
    assert owner_sql(
        "SELECT status, subscription_ref FROM billing_checkout WHERE id = %s",
        started_a["checkoutId"],
    ) == [("refused", y_a)]
    ended = [t[2] for t in tasks(owner_sql) if t[0] == "end_subscription" and t[3] == reason]
    assert ended == [y_a]
    assert paystack.subscriptions[y_b]["status"] == "active"
    assert (await hook(client, "paystack", charge_b)).status_code == 200
    assert (await hook(client, "paystack", created_b)).status_code == 200
    assert account(owner_sql, b) == ("growth", "active", y_b, False)
    assert paystack.subscriptions[y_b]["status"] == "active"


# --- Review round 7: a checkout that lapsed here may still bind for 72 hours, if paid ---------


async def _lapsed_checkout(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    paystack: Any,
    headers: dict,
    case: str,
    *,
    hours: float = 1,
    paid_hours: float | None = None,
) -> str:
    """A Growth checkout of payer P's (another payer's for ``other_payer``) that lapsed here
    ``hours`` ago, paid on Paystack 5 minutes before it lapsed (``paid_hours`` ago, when given)
    unless ``unpaid``, its ``charge.success`` not applied here yet. Returns its reference."""
    if case == "other_payer":
        b, b_headers = await workspace(client, login, "Lapsed Other Payer Ltd")
    else:
        b, b_headers = await second_workspace(client, headers, f"Lapsed B {case} Ltd"), headers
    started = await checkout(client, b, b_headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    now = datetime.now(UTC)
    lapsed = now - timedelta(hours=hours)
    if case != "unpaid":
        paystack.subscribe_on_pay = False
        paystack.clock = (
            lapsed - timedelta(minutes=5)
            if paid_hours is None
            else now - timedelta(hours=paid_hours)
        )
        paystack.pay(ref)
        paystack.clock = None
    owner_sql(
        "UPDATE billing_checkout SET status = 'expired', expires_at = %s, created_at = %s "
        "WHERE id = %s",
        lapsed,
        lapsed - billing_service.CHECKOUT_TTL,
        started["checkoutId"],
    )
    return ref


def _verify_unanswered(stripe: Any, paystack: Any, ref: str) -> None:
    """Verify Transaction for ``ref`` answers 503 every time; everything else as usual."""

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if request.method == "GET" and request.url.path == f"/transaction/verify/{ref}":
            return httpx.Response(503, json={"status": False, "message": "Unavailable"})
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))


def _verify_unnamed(stripe: Any, paystack: Any, ref: str) -> None:
    """Verify Transaction for ``ref`` answers as Paystack does, its customer's code left out
    (the payer not named); everything else as usual."""

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        answer = paystack.handle(request)
        if request.method == "GET" and request.url.path == f"/transaction/verify/{ref}":
            body = answer.json()
            body["data"]["customer"].pop("customer_code", None)
            return httpx.Response(200, json=body)
        return answer

    http.set_transport(httpx.MockTransport(route))


def _verify_counted(stripe: Any, paystack: Any) -> list[str]:
    """Every Verify Transaction call's reference, in order; everything as usual."""
    asked: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.stripe.com":
            return stripe.handle(request)
        if request.method == "GET" and request.url.path.startswith("/transaction/verify/"):
            asked.append(request.url.path.rsplit("/", 1)[-1])
        return paystack.handle(request)

    http.set_transport(httpx.MockTransport(route))
    return asked


async def _scheduled_change_and_stray(
    client: AsyncClient, login: Any, owner_sql: Any, paystack: Any, name: str
) -> tuple[str, dict, str, str]:
    """Workspace A (payer P) with a change to Growth scheduled: returns A, its headers, P's old
    subscription and the change's own. The stray is made by the caller, after the checkout."""
    a, headers = await workspace(client, login, name)
    await paid_paystack(client, paystack, a, headers)
    old = account(owner_sql, a)[2]
    r = await client.post(f"{base(a)}/change", json={"plan": "growth"}, headers=headers)
    assert r.status_code == 200, r.text
    ((_, kept),) = _record(owner_sql, a)
    return a, headers, old, kept


def _stray(owner_sql: Any, paystack: Any, a: str, old: str) -> str:
    """A Growth subscription of P's due on A's change day, made now and held by no workspace."""
    customer = paystack.subscriptions[old]["customer"]
    (starts,) = owner_sql(
        "SELECT starts_at FROM billing_checkout WHERE kind = 'change' AND tenant_id = %s", a
    )[0]
    (code,) = [c for c, p in paystack.plans.items() if p["name"] == "growth month"]
    return str(paystack._subscription(customer, paystack.plans[code], starts)["subscription_code"])


@pytest.mark.parametrize(
    ("case", "holds"),
    [
        ("paid", True),  # paid by P within the window: it may still bind the stray
        ("no_answer", True),  # Verify Transaction does not answer: unknown, it may
        ("no_answer_48h", True),  # lapsed 48 hours ago, no answer: still within 72 hours
        ("unnamed_payer", True),  # paid, the answer names no payer: it may be P's
        ("paid_after_lapse", True),  # lapsed 73 hours ago, paid an hour ago: from the payment
        ("unpaid", False),  # abandoned: no payment to bind anything
        ("other_payer", False),  # paid by another customer: never P's subscription
        ("past_window", False),  # lapsed 73 hours ago, paid before: past Paystack's retries
        ("no_answer_past_window", False),  # lapsed 73 hours ago, no answer: from the lapse
    ],
)
async def test_the_sweep_counts_a_lapsed_checkout_only_while_its_payment_may_bind(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    case: str,
    holds: bool,
) -> None:
    """Review round 7 (ADR-032 section 6's open decision): a checkout that lapsed here (30
    minutes) can still have been paid on Paystack before it lapsed, its ``charge.success`` not
    applied yet; Paystack retries a webhook for 72 hours (Webhooks, read 31 Dec 2026). For 72
    hours after it lapsed, Verify Transaction is asked: only a payment by the stray's payer, or
    no answer, holds the stray back; the sweep then leaves it and looks again. Otherwise the
    stray is A's change's and is ended. Review round 8: the 72 hours run from the payment
    when Verify names a later one (``paid_at``; the reviewer's N-4), else from the lapse;
    48 hours after the lapse is still within them (the reviewer's L12), and a payment whose
    payer the answer does not name still holds (the reviewer's L3)."""
    stripe, paystack = billing
    a, headers, old, kept = await _scheduled_change_and_stray(
        client, login, owner_sql, paystack, f"Lapsed Sweep {case} Ltd"
    )
    hours = {"no_answer_48h": 48, "paid_after_lapse": 73, "past_window": 73}
    hours["no_answer_past_window"] = 73
    ref = await _lapsed_checkout(
        client,
        login,
        owner_sql,
        paystack,
        headers,
        case,
        hours=hours.get(case, 1),
        paid_hours=1 if case == "paid_after_lapse" else None,
    )
    stray = _stray(owner_sql, paystack, a, old)
    if case.startswith("no_answer"):
        _verify_unanswered(stripe, paystack, ref)
    elif case == "unnamed_payer":
        _verify_unnamed(stripe, paystack, ref)
    await jobs.sweep_once(datetime.now(UTC) + timedelta(hours=2))
    checked = owner_sql(
        "SELECT checked_at IS NOT NULL FROM billing_checkout WHERE kind = 'change' "
        "AND tenant_id = %s",
        a,
    )
    if holds:
        assert sorted(charging(paystack, old)) == sorted([kept, stray])
        assert checked == [(False,)]  # looked at again at the next sweep
        assert "billing.plan_change_duplicate_ended" not in audit_actions(owner_sql, a)
    else:
        assert charging(paystack, old) == [kept]
        assert ("end_subscription", "paystack", stray, "duplicate_change", "done") in tasks(
            owner_sql
        )
        assert checked == [(True,)]
    assert _record(owner_sql, a) == [("scheduled", kept)]
    assert alerts(staff) == []


@pytest.mark.parametrize("case", ["paid", "unpaid"])
async def test_the_webhook_counts_a_lapsed_checkout_only_if_its_payment_may_bind(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    case: str,
) -> None:
    """Review round 7, the same at the stray's own ``subscription.create``: a checkout that
    lapsed an hour ago and was paid by P holds the stray (the event is tried again); unpaid, it
    does not, and the stray is ended as A's change's."""
    _, paystack = billing
    a, headers, old, kept = await _scheduled_change_and_stray(
        client, login, owner_sql, paystack, f"Lapsed Hook {case} Ltd"
    )
    await _lapsed_checkout(client, login, owner_sql, paystack, headers, case)
    stray = _stray(owner_sql, paystack, a, old)
    answer = await hook(client, "paystack", paystack.event("subscription.create", stray))
    assert answer.status_code == 200
    if case == "paid":
        assert sorted(charging(paystack, old)) == sorted([kept, stray])
        assert ("paystack", "pending", "unknown", 1) in event_rows(owner_sql)
    else:
        assert charging(paystack, old) == [kept]
        assert ("paystack", "done", "duplicate_ended", 1) in event_rows(owner_sql)
    assert alerts(staff) == []


@pytest.mark.parametrize(("hours", "shown"), [(1, True), (73, False)])
async def test_rb26_r2_shows_a_lapsed_checkout_only_within_72_hours(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    hours: int,
    shown: bool,
) -> None:
    """Review round 7, R7-2: RB-26's R2, run as written, lists a checkout that lapsed here (its
    payer not known) only within the 72 hours the code counts it in; an open one always."""
    _, paystack = billing
    a, headers = await workspace(client, login, f"RB26 Window {hours} Ltd")
    await paid_paystack(client, paystack, a, headers)
    customer = owner_sql("SELECT customer_ref FROM billing_account WHERE tenant_id = %s", a)[0][0]
    b = await second_workspace(client, headers, f"RB26 Window B {hours} Ltd")
    lapsed_one = await checkout(client, b, headers, plan="growth", currency="NGN")
    lapsed = datetime.now(UTC) - timedelta(hours=hours)
    owner_sql(
        "UPDATE billing_checkout SET status = 'expired', expires_at = %s, created_at = %s "
        "WHERE id = %s",
        lapsed,
        lapsed - billing_service.CHECKOUT_TTL,
        lapsed_one["checkoutId"],
    )
    c = await second_workspace(client, headers, f"RB26 Window C {hours} Ltd")
    open_one = await checkout(client, c, headers, plan="growth", currency="NGN")
    (plan,) = [c for c, p in paystack.plans.items() if p["name"] == "growth month"]
    values = {"customer_code": customer, "plan_code": plan}
    ids = {str(row[1]) for row in rb26(owner_sql, "R2", **values)}
    assert (lapsed_one["checkoutId"] in ids) is shown
    assert open_one["checkoutId"] in ids


# --- Review round 8: what is asked of Verify, and when staff were told of a subscription -------


async def test_an_ordinary_purchase_asks_nothing_about_lapsed_checkouts(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 8, S-1 (the reviewer's L7): three Growth checkouts in other workspaces
    lapsed here an hour ago unpaid; then workspace C buys Growth and binds it at once. C's
    ``subscription.create`` is about a subscription C holds, which no payment binds, so
    nothing is asked of Verify Transaction about the lapsed checkouts (one call each before)."""
    stripe, paystack = billing
    _, headers = await workspace(client, login, "Abandons Ltd")
    lapsed = [
        await _lapsed_checkout(client, login, owner_sql, paystack, headers, "unpaid")
        for _ in range(3)
    ]
    c, c_headers = await workspace(client, login, "Buys Growth Ltd")
    asked = _verify_counted(stripe, paystack)
    started = await checkout(client, c, c_headers, plan="growth", currency="NGN")
    paystack.subscribe_on_pay = True
    events = paystack.pay(f"co-{started['checkoutId']}")
    assert [e["event"] for e in events] == ["charge.success", "subscription.create"]
    for event in events:
        assert (await hook(client, "paystack", event)).status_code == 200
    assert account(owner_sql, c)[:2] == ("growth", "active")
    assert [ref for ref in asked if ref in lapsed] == []
    assert alerts(staff) == []


async def test_at_most_the_cap_of_lapsed_checkouts_is_asked_and_the_rest_counted_in_the_log(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Review round 8, S-1: with the cap at 2, three Growth checkouts lapsed here unpaid (1, 2
    and 3 hours ago) beside A's change's stray. The sweep asks Verify Transaction about the two
    newest only; the third is unknown, so the stray is held, and the log counts what was not
    asked (names and numbers only, no reference, no email)."""
    stripe, paystack = billing
    monkeypatch.setattr(billing_service, "LAPSED_VERIFY_CAP", 2)
    a, headers, old, kept = await _scheduled_change_and_stray(
        client, login, owner_sql, paystack, "Capped Ltd"
    )
    refs = [
        await _lapsed_checkout(client, login, owner_sql, paystack, headers, "unpaid", hours=h)
        for h in (1, 2, 3)
    ]
    stray = _stray(owner_sql, paystack, a, old)
    asked = _verify_counted(stripe, paystack)
    with caplog.at_level(logging.WARNING, logger="cloudoptics.billing.service"):
        await jobs.sweep_once(datetime.now(UTC) + timedelta(hours=2))
    assert sorted(set(asked)) == sorted(refs[:2])  # the newest two, never the third
    assert sorted(charging(paystack, old)) == sorted([kept, stray])  # the third may still bind
    capped = [r.getMessage() for r in caplog.records if "past the cap" in r.getMessage()]
    assert capped and set(capped) == {
        "billing: 1 lapsed paystack checkouts past the cap of 2 were not verified"
    }
    assert alerts(staff) == []


async def test_a_lapsed_checkout_holds_back_no_subscription_a_workspace_holds(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 8, S-1: no payment binds a subscription a workspace holds (``_candidate``),
    so Verify is not asked about it, and a Growth checkout that lapsed here an hour ago does not
    hold it back either: ``payment_may_bind`` is false for A's change's own subscription, and
    still true for the stray beside it that no workspace holds."""
    _, paystack = billing
    a, headers, old, kept = await _scheduled_change_and_stray(
        client, login, owner_sql, paystack, "Held Not Asked Ltd"
    )
    await _lapsed_checkout(client, login, owner_sql, paystack, headers, "unpaid")
    stray = _stray(owner_sql, paystack, a, old)
    plugin = registry.get("paystack")
    held, loose = [await plugin.subscriptions.fetch(ref) for ref in (kept, stray)]
    assert await billing_service.lapsed_unpaid("paystack", [held]) == {}
    async with get_sessionmaker()() as session, session.begin():
        assert await billing_service.payment_may_bind(session, "paystack", held) is False
        assert await billing_service.payment_may_bind(session, "paystack", loose) is True


@pytest.mark.parametrize(("made_hours", "asked"), [(0, True), (80, False)])
async def test_a_checkout_that_lapsed_before_the_window_is_asked_about_only_for_a_new_subscription(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
    made_hours: int,
    asked: bool,
) -> None:
    """Review round 8, item 2 (the reviewer's L13): a Growth checkout that lapsed here 100 hours
    ago, paid by P 5 minutes before it lapsed. For a stray made just now, a payment that made it
    may have come within the last 72 hours, so Verify Transaction is asked about that checkout
    (one of the 20 newest before the window); its payment came before them, so it holds nothing
    back. For a stray made 80 hours ago, the payment that made it came earlier still, past
    Paystack's retries: nothing is asked."""
    stripe, paystack = billing
    a, headers, old, _kept = await _scheduled_change_and_stray(
        client, login, owner_sql, paystack, f"Before Window {made_hours} Ltd"
    )
    ref = await _lapsed_checkout(client, login, owner_sql, paystack, headers, "paid", hours=100)
    if made_hours:
        paystack.clock = datetime.now(UTC) - timedelta(hours=made_hours)
    stray = _stray(owner_sql, paystack, a, old)
    paystack.clock = None
    loose = await registry.get("paystack").subscriptions.fetch(stray)
    calls = _verify_counted(stripe, paystack)
    cleared = await billing_service.lapsed_unpaid("paystack", [loose])
    assert calls == ([ref] if asked else [])
    async with get_sessionmaker()() as session, session.begin():
        assert await billing_service.payment_may_bind(session, "paystack", loose, cleared) is False
    assert alerts(staff) == []


async def _alerted(ref: str) -> None:
    """Staff are told of ``ref`` as the code tells them: an ``alert`` task naming it."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        await billing_outbox.alert(session, "change_unknown", "paystack", ref)
        queued = billing_outbox.take(session)
    await billing_outbox.kick(queued)


async def test_a_payment_binds_its_subscription_though_staff_were_told_of_it(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 8 (the reviewer's n8): only an ``end_subscription`` task says our side
    ended a subscription. Payer P buys Growth in workspace A; before A's payment is applied,
    staff are told of Y_A (an ``alert`` task names it). A still binds Y_A, and nothing ends it."""
    _stripe, paystack = billing
    a, headers = await workspace(client, login, "Told Of It Ltd")
    started = await checkout(client, a, headers, plan="growth", currency="NGN")
    ref = f"co-{started['checkoutId']}"
    paystack.subscribe_on_pay = False
    (charge,) = paystack.pay(ref)
    created = paystack.create_subscription_for(ref)
    y_a = created["data"]["subscription_code"]
    await _alerted(y_a)
    assert ("alert", "paystack", y_a) in [t[:3] for t in tasks(owner_sql)]
    assert (await hook(client, "paystack", charge)).status_code == 200
    assert (await hook(client, "paystack", created)).status_code == 200
    assert account(owner_sql, a) == ("growth", "active", y_a, False)
    assert paystack.subscriptions[y_a]["status"] == "active"
    assert [t for t in tasks(owner_sql) if t[0] == "end_subscription" and t[2] == y_a] == []
