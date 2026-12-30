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
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from test_data_deletion import Outbox, outbox, workspace  # noqa: F401 - fixture

from cloudoptics.billing import jobs
from cloudoptics.billing import outbox as billing_outbox
from cloudoptics.billing import service as billing_service
from cloudoptics.billing.providers import http
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope

from .test_billing_lifecycle import (  # noqa: F401 - fixtures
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


async def test_a_create_paystack_commits_as_the_change_is_undone_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F1: on the last attempt the create is answered 503 with nothing made
    yet, so the old subscription is enabled again; Paystack commits the create as the enable
    is answered. The look before the outcome finds it while the old one renews: it is ended
    and audited, so the customer is never charged twice, and the outcome is still undone."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Undone Late Ltd"
    )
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


async def test_a_late_create_found_when_the_change_is_recorded_is_ended(
    client: AsyncClient,
    login: Any,
    owner_sql: Any,
    billing: Any,  # noqa: F811
    staff: Outbox,  # noqa: F811
) -> None:
    """Review round 3, F2(a): attempt 2's create is answered 503 with nothing made; attempt 3
    looks, finds nothing and makes its own, and Paystack commits attempt 2's create as attempt
    3's is answered. Recording the change looks again: the other one is ended and audited,
    and the recorded one is kept."""
    stripe, paystack = billing
    tenant, _, old, task_id = await _pending_change(
        client, login, owner_sql, paystack, "Recorded Late Ltd"
    )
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
