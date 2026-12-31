"""No outside call while a request holds a database connection or a lock (ADR-029 §8, 3a-HOLD).

A request's connection is a third of the API's pool, so the three slow outside calls a request
made inside its transaction (the scan check's AWS calls, the workspace invite email, the
connect-invite email) now run after the request committed and gave its connection back, and
their outcome is recorded in a short second transaction with the same tenant context.

Each outside call is faked with one that stops when it is made, until the test lets it go.
While it is stopped the test reads the database from outside the app: the request pool lends
no connection, the app role has no transaction open (so no row lock), no advisory lock is held
(the audit chain's or the daily send cap's), what the request wrote is already committed, and
every request connection can be taken (as other requests would), in the style of
``test_rate_limits.py::test_3a_3_a_429_never_takes_a_request_connection``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError
from fake_aws import client_error
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from test_data_deletion import workspace
from test_inventory import FakeFactory, World, setup

from cloudoptics.connectors import aws, crypto, service
from cloudoptics.connectors import routes as connection_routes
from cloudoptics.notifications import email as email_module
from cloudoptics.notifications.email import Email, EmailError, set_mailer
from cloudoptics.platform import db
from cloudoptics.platform.settings import get_settings

# Short wall-clock waits on a held pool (asyncio.timeout(2), took < 5; 3a-HOLD).
# CI runs this module's tests alone in the timing shard (docs/11f §1.7).
pytestmark = pytest.mark.timing

Sql = Callable[..., list[tuple[Any, ...]]]
APP_IN_TRANSACTION = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = 'cloudoptics_app' AND xact_start IS NOT NULL"
)
ADVISORY_LOCKS = (
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)
WAIT_S = 15.0  # a stopped call gives up after this, so a failing test cannot hang


class Gate:
    """An outside call that stops when it is made, until the test lets it go."""

    def __init__(self, calls: int = 1) -> None:
        self.calls = calls
        self.made = 0
        self.entered = threading.Event()
        self.go = threading.Event()
        self._lock = threading.Lock()

    def _arrive(self) -> None:
        with self._lock:
            self.made += 1
            if self.made >= self.calls:
                self.entered.set()

    def stop(self) -> None:
        """From a thread (the AWS calls run in the threadpool)."""
        self._arrive()
        if not self.go.wait(WAIT_S):
            raise TimeoutError("the test never let the call go")

    async def astop(self) -> None:
        """From the event loop (the mailer is async)."""
        self._arrive()
        if not await asyncio.to_thread(self.go.wait, WAIT_S):
            raise TimeoutError("the test never let the call go")


class GatedOutbox:
    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        await self.gate.astop()
        self.sent.append(email)


class GatedFactory(FakeFactory):
    """test_inventory's AWS world, whose AssumeRole stops for the gate."""

    def __init__(self, world: Any, gate: Gate) -> None:
        super().__init__(world)
        self.gate = gate

    def assume(self, role_arn: str, external_id: str, name: str, **kwargs: Any) -> Any:
        self.gate.stop()
        return super().assume(role_arn, external_id, name)


def database_now(owner_sql: Sql) -> dict[str, int]:
    """What the app holds on the database right now, read from outside the app."""
    return {
        "checked_out": db.get_engine().pool.checkedout(),
        "app_transactions": int(owner_sql(APP_IN_TRANSACTION)[0][0]),
        "advisory_locks": int(owner_sql(ADVISORY_LOCKS)[0][0]),
    }


NOTHING_HELD = {"checked_out": 0, "app_transactions": 0, "advisory_locks": 0}


async def while_outside(gate: Gate, owner_sql: Sql, also: Callable[[], Any] = dict) -> Any:
    """Once the outside call is made: what the database holds, then every request connection
    taken at once (another request's view), then the call let go."""
    try:
        assert await asyncio.to_thread(gate.entered.wait, WAIT_S), "no outside call was made"
        seen = {**database_now(owner_sql), **also()}
        settings = get_settings()
        engine = db.get_engine()
        async with asyncio.timeout(2):  # under db_pool_timeout: a held connection would show
            held = [
                await engine.connect()
                for _ in range(settings.db_pool_size + settings.db_max_overflow)
            ]
        for conn in held:
            await conn.close()
        return seen
    finally:
        gate.go.set()


@pytest.fixture
def no_mailer() -> Iterator[None]:
    yield
    set_mailer(None)


def admin_email() -> str:
    return f"cloud-admin-{uuid.uuid4().hex[:6]}@example.com"


async def send_connect_invite(client: AsyncClient, tenant: str, headers: dict[str, str]) -> Any:
    return await client.post(
        f"/v1/tenants/{tenant}/connect-invites",
        json={"email": admin_email(), "provider": "aws"},
        headers=headers,
    )


# --- 1. the workspace invite email ----------------------------------------------------------


async def test_3a_3_the_invite_email_goes_out_with_no_connection_or_lock_held(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    tenant, headers = await workspace(client, login, "Invite Ltd")
    gate = Gate()
    box = GatedOutbox(gate)
    set_mailer(box)
    to = f"new-{uuid.uuid4().hex[:6]}@example.com"

    def committed() -> dict[str, int]:
        return {
            "invite": owner_sql("SELECT count(*) FROM invite WHERE email = %s", to)[0][0],
            "audit": owner_sql(
                "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action = "
                "'invite.created' AND after->>'email' = %s",
                tenant,
                to,
            )[0][0],
        }

    task = asyncio.create_task(
        client.post(
            f"/v1/tenants/{tenant}/invites", json={"email": to, "role": "viewer"}, headers=headers
        )
    )
    seen = await while_outside(gate, owner_sql, committed)
    r = await task
    # The invite and its audit row were committed together before the email went out.
    assert seen == {**NOTHING_HELD, "invite": 1, "audit": 1}
    assert r.status_code == 201, r.text
    assert r.json()["emailSent"] is True and r.json()["email"] == to
    assert [e.to for e in box.sent] == [[to]]


# --- 2. the connect-invite email ------------------------------------------------------------


async def test_3a_3_the_connect_invite_email_goes_out_after_the_send_cap_lock_is_released(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    tenant, headers = await workspace(client, login, "Hand Off Ltd")
    gate = Gate()
    set_mailer(GatedOutbox(gate))

    def committed() -> dict[str, Any]:
        rows = owner_sql("SELECT email_sent FROM connect_invite WHERE tenant_id = %s", tenant)
        audit = owner_sql(
            "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action = "
            "'connect_invite.sent'",
            tenant,
        )
        return {"rows": rows, "audit": audit[0][0]}

    task = asyncio.create_task(send_connect_invite(client, tenant, headers))
    seen = await while_outside(gate, owner_sql, committed)
    r = await task
    # The invite and its audit row are committed, its email not yet recorded as sent.
    assert seen == {**NOTHING_HELD, "rows": [(False,)], "audit": 1}
    assert r.status_code == 201, r.text
    assert r.json()["emailSent"] is True
    # The outcome was recorded after the send, in the request's second transaction.
    assert owner_sql("SELECT email_sent FROM connect_invite WHERE tenant_id = %s", tenant) == [
        (True,)
    ]
    assert len(r.headers.get_list("server-timing")) == 1


async def test_3a_3_the_daily_send_cap_stays_exact_when_sends_race(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """The advisory lock still covers the day's count, the replacement of the open request
    and the insert; only the email moved out. Six sends to the same address at once, each
    replacing the open one, with the replacement's audit write slowed down (the window
    between the count and the insert): exactly the cap's worth get through."""
    from test_invites import Outbox

    from cloudoptics.audit import log as audit_log

    tenant, headers = await workspace(client, login, "Race Ltd")
    to = admin_email()
    body = {"email": to, "provider": "aws"}
    url = f"/v1/tenants/{tenant}/connect-invites"
    set_mailer(Outbox())
    assert (await client.post(url, json=body, headers=headers)).status_code == 201
    monkeypatch.setattr(get_settings(), "connect_invites_per_day", 3)
    real = audit_log.record

    async def slow(session: Any, **kwargs: Any) -> Any:
        if kwargs.get("action") == "connect_invite.revoked":
            await asyncio.sleep(0.2)
        return await real(session, **kwargs)

    monkeypatch.setattr(audit_log, "record", slow)
    answers = await asyncio.gather(
        *(client.post(url, json=body, headers=headers) for _ in range(6))
    )
    assert sorted(r.status_code for r in answers) == [201, 201, 429, 429, 429, 429]
    rows = owner_sql(
        "SELECT count(*), count(*) FILTER (WHERE revoked_at IS NULL) FROM connect_invite "
        "WHERE tenant_id = %s",
        tenant,
    )
    assert rows == [(3, 1)]  # the cap, and one open request: the last one replaced the rest


async def test_3a_3_a_crash_before_the_outcome_is_recorded_leaves_the_copy_link_state(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """The process dying after the commit and before the second transaction leaves what a
    failed send leaves: the invite with ``email_sent`` false (the column's default), so the
    web shows the copy-link fallback; the audit row is there with the invite."""
    from test_invites import Outbox

    tenant, headers = await workspace(client, login, "Crash Ltd")
    box = Outbox()
    set_mailer(box)

    async def dies(session: Any) -> None:
        raise RuntimeError("the process died here")

    monkeypatch.setattr(db, "resume", dies)
    with pytest.raises(RuntimeError):
        await send_connect_invite(client, tenant, headers)
    monkeypatch.undo()
    assert len(box.sent) == 1
    assert owner_sql("SELECT email_sent FROM connect_invite WHERE tenant_id = %s", tenant) == [
        (False,)
    ]
    listed = await client.get(f"/v1/tenants/{tenant}/connect-invites", headers=headers)
    assert [i["emailSent"] for i in listed.json()] == [False]


# --- a busy database after the send ---------------------------------------------------------


async def full_after_the_send(size: int, call: Callable[[], Any]) -> tuple[Any, GatedOutbox]:
    """``call``'s email stopped, every request connection taken, then the email let go: its
    second transaction finds the pool full."""
    gate = Gate()
    box = GatedOutbox(gate)
    set_mailer(box)
    task = asyncio.create_task(call())
    held: list[Any] = []
    try:
        assert await asyncio.to_thread(gate.entered.wait, WAIT_S), "no email was sent"
        engine = db.get_engine()
        held = [await engine.connect() for _ in range(size)]
    finally:
        gate.go.set()
    try:
        return await task, box
    finally:
        for conn in held:
            await conn.close()


def deletion_state(owner_sql: Sql, tenant: str) -> tuple[str, int]:
    status = owner_sql("SELECT status FROM tenant WHERE id = %s", tenant)[0][0]
    logged = owner_sql(
        "SELECT count(*) FROM notification WHERE tenant_id = %s AND kind = 'data_deletion'",
        tenant,
    )[0][0]
    return status, int(logged)


async def test_3a_3_a_full_pool_after_the_send_answers_what_happened_not_busy(
    client: AsyncClient, login, owner_sql: Sql, no_mailer, small_pool: int, caplog
) -> None:  # type: ignore[no-untyped-def]
    """The connect invite and the workspace deletion are committed and their email sent when
    the second transaction finds every request connection taken. The answer is what happened
    (the invite with ``emailSent`` true; the deletion scheduled), never a "busy, try again"
    whose retry would replace the invite just emailed (its link dead, a second email, two of
    the day's sends) or answer 409. What stays unrecorded is what a crash there leaves: the
    invite's ``email_sent`` false, no line in the email log. Logged by type and ids only."""
    caplog.set_level(logging.WARNING)
    tenant, headers = await workspace(client, login, "Busy Ltd")
    to = admin_email()
    r, box = await full_after_the_send(
        small_pool,
        lambda: client.post(
            f"/v1/tenants/{tenant}/connect-invites",
            json={"email": to, "provider": "aws"},
            headers=headers,
        ),
    )
    assert r.status_code == 201, r.text
    invite = r.json()
    assert (invite["email"], invite["emailSent"], invite["revokedAt"]) == (to, True, None)
    assert [e.to for e in box.sent] == [[to]]
    assert owner_sql(
        "SELECT id::text, email_sent, revoked_at IS NULL FROM connect_invite WHERE tenant_id = %s",
        tenant,
    ) == [(invite["id"], False, True)]

    r, box = await full_after_the_send(
        small_pool,
        lambda: client.post(
            f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Busy Ltd"}, headers=headers
        ),
    )
    assert r.status_code == 202, r.text
    assert r.json()["deletion"]["status"] == "scheduled"
    assert len(box.sent) == 1
    assert deletion_state(owner_sql, tenant) == ("deleting", 0)

    said = [
        r.getMessage()
        for r in caplog.records
        if r.name in ("cloudoptics.connectors.handoff", "cloudoptics.privacy.routes")
    ]
    assert said == [
        f"connect invite {invite['id']} for tenant {tenant}: email outcome not recorded: "
        "TimeoutError",
        f"deletion email for tenant {tenant}: its log line not recorded: TimeoutError",
    ]


class _NoSlotError(Exception):
    sqlstate = "53300"


async def test_3a_3_postgres_out_of_connections_after_the_send_answers_what_happened(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """PostgreSQL refusing the second transaction's connection (53300, "too many
    connections") is the same "busy": the answers stand. Any other failure there still fails
    the request (the crash test above)."""
    from test_invites import Outbox

    tenant, headers = await workspace(client, login, "Full Ltd")
    box = Outbox()
    set_mailer(box)

    async def refused(session: Any) -> None:
        raise OperationalError("connect", None, _NoSlotError("sorry, too many clients already"))

    monkeypatch.setattr(db, "resume", refused)
    r = await send_connect_invite(client, tenant, headers)
    assert r.status_code == 201, r.text
    assert r.json()["emailSent"] is True
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Full Ltd"}, headers=headers
    )
    assert r.status_code == 202, r.text
    assert len(box.sent) == 2
    assert deletion_state(owner_sql, tenant) == ("deleting", 0)


# --- found by the sweep: the workspace deletion emails ---------------------------------------


async def test_3a_3_deletion_emails_go_out_after_the_audit_lock_and_tenant_row_are_released(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """Scheduling and cancelling a workspace's deletion email its admins: the tenant's new
    status and the audit row commit first, the email log line is written after the send."""
    tenant, headers = await workspace(client, login, "Closing Ltd")
    url = f"/v1/tenants/{tenant}/deletion"

    def committed() -> dict[str, Any]:
        return {
            "status": owner_sql("SELECT status FROM tenant WHERE id = %s", tenant)[0][0],
            "logged": owner_sql(
                "SELECT count(*) FROM notification WHERE tenant_id = %s AND kind = 'data_deletion'",
                tenant,
            )[0][0],
        }

    steps: list[tuple[Any, ...]] = []
    for call, status in (
        (lambda: client.post(url, json={"confirmName": "Closing Ltd"}, headers=headers), 202),
        (lambda: client.delete(url, headers=headers), 204),
    ):
        gate = Gate()
        set_mailer(GatedOutbox(gate))
        task = asyncio.create_task(call())
        seen = await while_outside(gate, owner_sql, committed)
        r = await task
        assert r.status_code == status, r.text
        steps.append((seen, committed()))
    assert steps == [
        ({**NOTHING_HELD, "status": "deleting", "logged": 0}, {"status": "deleting", "logged": 1}),
        ({**NOTHING_HELD, "status": "active", "logged": 1}, {"status": "active", "logged": 2}),
    ]
    sent = owner_sql(
        "SELECT DISTINCT status FROM notification WHERE tenant_id = %s AND kind = 'data_deletion'",
        tenant,
    )
    assert sent == [("sent",)]


# --- 3. the scan check's AWS calls ----------------------------------------------------------


@pytest.fixture
def aws_world() -> Iterator[World]:
    """test_inventory's AWS: two accounts, the member one without the resource role."""
    world = World()
    world.no_access = {"555555555555"}
    service.set_session_factory(FakeFactory(world))
    yield world
    service.set_session_factory(None)


@pytest.fixture
def queued(monkeypatch) -> list[str]:  # type: ignore[no-untyped-def]
    import cloudoptics.platform.jobs as platform_jobs
    from cloudoptics.inventory import jobs

    found: list[str] = []

    async def fake_defer(app: Any, tenant_id: str, connection_id: str) -> None:
        found.append(connection_id)

    monkeypatch.setattr(jobs, "defer_scan", fake_defer)
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    return found


async def test_3a_3_the_scan_checks_aws_with_no_connection_held(
    client: AsyncClient, login, owner_sql: Sql, aws_world, queued, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    gate = Gate()
    service.set_session_factory(GatedFactory(aws_world, gate))
    # The External ID's decryption (KMS when configured) runs outside the transaction too.
    decrypted: list[dict[str, int]] = []
    real = service.get_encryptor()

    class Watched:
        def decrypt(self, ciphertext: bytes, tenant_id: uuid.UUID) -> str:
            decrypted.append(database_now(owner_sql))
            return real.decrypt(ciphertext, tenant_id)

        def encrypt(self, plaintext: str, tenant_id: uuid.UUID) -> bytes:
            return real.encrypt(plaintext, tenant_id)

        def needs_upgrade(self, ciphertext: bytes) -> bool:
            return real.needs_upgrade(ciphertext)

    monkeypatch.setattr(service, "get_encryptor", lambda: Watched())
    task = asyncio.create_task(
        client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
    )
    seen = await while_outside(gate, owner_sql)
    r = await task
    assert seen == NOTHING_HELD
    assert decrypted == [NOTHING_HELD]
    assert r.status_code == 202, r.text
    assert r.json() == {
        "status": "queued",
        "accounts": [
            {
                "awsAccountId": a,
                "access": a == account,
                "error": None if a == account else e,
                "rollout": None,
            }
            for a, e in sorted([(account, None), ("555555555555", "AccessDenied")])
        ],
    }
    # The second transaction wrote the access and queued the scan.
    assert queued == [connection]
    access = owner_sql(
        "SELECT provider_account_id, resource_access FROM cloud_account "
        "WHERE connection_id = %s ORDER BY 1",
        connection,
    )
    assert dict(access) == {account: True, "555555555555": False}


async def test_3a_3_aws_that_never_answers_ends_the_check_with_timeout_not_500(
    client: AsyncClient, login, owner_sql: Sql, aws_world, queued, monkeypatch, caplog
) -> None:  # type: ignore[no-untyped-def]
    """Past the check's deadline an account is answered ``access: false, error: Timeout`` and
    its stored access is left as it was (it was not checked); the accounts AWS answered are
    stored and the scan is queued as before. The log names the account and the type only."""
    caplog.set_level(logging.WARNING, logger="cloudoptics.connectors.routes")
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    aws_world.no_access = set()
    first, last = sorted([account, "555555555555"])  # the order the accounts are checked in
    owner_sql(
        "UPDATE cloud_account SET resource_access = (provider_account_id = %s) "
        "WHERE connection_id = %s",
        last,
        connection,
    )
    hung = Gate()

    class LastHangs(FakeFactory):
        def assume(self, role_arn: str, external_id: str, name: str, **_: Any) -> Any:
            if role_arn.split(":")[4] == last:
                hung.stop()
            return super().assume(role_arn, external_id, name)

    service.set_session_factory(LastHangs(aws_world))
    monkeypatch.setattr(connection_routes, "CHECK_DEADLINE_S", 0.5)
    started = time.monotonic()
    try:
        r = await client.post(
            f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers
        )
    finally:
        hung.go.set()
    took = time.monotonic() - started
    assert r.status_code == 202, r.text
    assert [(a["awsAccountId"], a["access"], a["error"]) for a in r.json()["accounts"]] == [
        (first, True, None),
        (last, False, "Timeout"),
    ]
    assert took < 5
    access = owner_sql(
        "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = %s",
        connection,
    )
    assert dict(access) == {first: True, last: True}  # the unanswered one kept its value
    assert queued == [connection]
    said = [r for r in caplog.records if r.name == "cloudoptics.connectors.routes"]
    assert [r.getMessage() for r in said] == [
        f"scan check of account {last} for tenant {tenant} did not finish: Timeout"
    ]
    assert not any(r.exc_info for r in said)


async def test_3a_3_a_scans_accounts_are_checked_at_once_within_the_deadline(
    client: AsyncClient, login, owner_sql: Sql, aws_world, queued, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """The accounts are checked in parallel (3a-HOLD-2): each AssumeRole waits here until the
    other has started too, which one-after-another checks never do. ``CHECK_PARALLEL`` bounds
    how many run at once: at 1 they cannot meet, and each ends as an unanswered account."""
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    url = f"/v1/tenants/{tenant}/connections/{connection}/scan"
    meet = threading.Barrier(2, timeout=3)

    class Together(FakeFactory):
        def assume(self, role_arn: str, external_id: str, name: str, **_: Any) -> Any:
            meet.wait()
            return super().assume(role_arn, external_id, name)

    service.set_session_factory(Together(aws_world))
    r = await client.post(url, headers=headers)
    assert r.status_code == 202, r.text
    answered = sorted([(account, True, None), ("555555555555", False, "AccessDenied")])
    assert [(a["awsAccountId"], a["access"], a["error"]) for a in r.json()["accounts"]] == answered
    monkeypatch.setattr(connection_routes, "CHECK_PARALLEL", 1)
    meet = threading.Barrier(2, timeout=0.5)
    r = await client.post(url, headers=headers)
    assert r.status_code == 200, r.text  # skipped: no account answered
    assert {(a["access"], a["error"]) for a in r.json()["accounts"]} == {
        (False, "BrokenBarrierError")
    }


STS_URL = "https://sts.eu-west-2.amazonaws.com"


def sts_error(code: str, status: int) -> Any:
    """A ClientError as botocore raises it for STS's answer (STS API reference, Common
    Errors: ThrottlingException 400, InternalFailure 500, ServiceUnavailable 503)."""
    from botocore.exceptions import ClientError

    return ClientError(
        {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "AssumeRole",
    )


@pytest.mark.parametrize(
    ("raised", "error"),
    [
        (EndpointConnectionError(endpoint_url=STS_URL), "EndpointConnectionError"),
        (ConnectTimeoutError(endpoint_url=STS_URL), "Timeout"),
        (ReadTimeoutError(endpoint_url=STS_URL), "Timeout"),
        # 3a-HOLD-2: AWS answering "not now" is no answer either.
        (sts_error("Throttling", 400), "Throttling"),
        (sts_error("ThrottlingException", 400), "ThrottlingException"),
        (sts_error("RequestLimitExceeded", 400), "RequestLimitExceeded"),
        (sts_error("InternalFailure", 500), "InternalFailure"),
        (sts_error("ServiceUnavailable", 503), "ServiceUnavailable"),
        (sts_error("SomethingNew", 502), "SomethingNew"),
        # Round 1: AWS answering about our own credentials is no answer about the customer's.
        (sts_error("ExpiredToken", 400), "ExpiredToken"),
        (sts_error("InvalidClientTokenId", 403), "InvalidClientTokenId"),
        (sts_error("RequestExpired", 400), "RequestExpired"),
        (
            aws.BrokerRenewalError(sts_error("AccessDenied", 403).response, "AssumeRole"),
            "AccessDenied",
        ),
    ],
)
async def test_3a_3_aws_unreachable_is_no_answer_not_no_access(
    client: AsyncClient, login, owner_sql: Sql, aws_world, queued, raised, error
) -> None:  # type: ignore[no-untyped-def]
    """botocore not reaching STS or not hearing back (a ``BotoCoreError``) is no answer, like
    the deadline: the account shows ``access: false`` with the error, and its stored access is
    kept. So is AWS answering "not now" (throttled, or HTTP 500 and above), or about our own
    credentials (expired, unknown, a refused renewal of the broker's). Only a real answer
    about the customer's role (a ``ClientError`` such as AccessDenied) is "no access"."""
    tenant, connection, account, headers = await setup(client, login, owner_sql)
    aws_world.no_access = set()
    first, last = sorted([account, "555555555555"])
    owner_sql(
        "UPDATE cloud_account SET resource_access = true WHERE connection_id = %s", connection
    )

    class Unreachable(FakeFactory):
        def assume(self, role_arn: str, external_id: str, name: str, **_: Any) -> Any:
            if role_arn.split(":")[4] == last:
                raise raised
            return super().assume(role_arn, external_id, name)

    service.set_session_factory(Unreachable(aws_world))
    r = await client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
    assert r.status_code == 202, r.text
    assert [(a["awsAccountId"], a["access"], a["error"]) for a in r.json()["accounts"]] == [
        (first, True, None),
        (last, False, error),
    ]
    access = owner_sql(
        "SELECT provider_account_id, resource_access FROM cloud_account WHERE connection_id = %s",
        connection,
    )
    assert dict(access) == {first: True, last: True}
    assert queued == [connection]


async def test_3a_3_a_connection_disconnected_during_the_check_is_not_scanned(
    client: AsyncClient, login, owner_sql: Sql, aws_world, queued
) -> None:  # type: ignore[no-untyped-def]
    """The second transaction checks the connection again: one disconnected while AWS
    answered gets the 409 it would have got a moment earlier, and nothing is queued."""
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    gate = Gate()
    service.set_session_factory(GatedFactory(aws_world, gate))

    def disconnect() -> dict[str, Any]:
        owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", connection)
        return {}

    task = asyncio.create_task(
        client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
    )
    await while_outside(gate, owner_sql, disconnect)
    r = await task
    assert r.status_code == 409, r.text
    assert queued == []
    running = owner_sql("SELECT count(*) FROM sync_run WHERE connection_id = %s", connection)
    assert running == [(0,)]


class PayerFactory:
    """A payer whose member account has no resource role yet: the billing role reads the
    member rollout (or hangs on it), and every AWS call records the botocore Config it got."""

    def __init__(self, member: str, hang: Gate | None = None) -> None:
        self.member = member
        self.hang = hang
        self.configs: list[Any] = []

    def assume(self, role_arn: str, external_id: str, name: str, **kwargs: Any) -> Any:
        self.configs.append(kwargs.get("config"))
        if name.endswith("-rollout"):
            if self.hang is not None:
                self.hang.stop()
            running = {"DetailedStatus": "RUNNING"}
            summaries = [{"Account": self.member, "StackInstanceStatus": running}]

            def client(service: str, region: str, config: Any = None) -> Any:
                self.configs.append(config)
                pages = SimpleNamespace(paginate=lambda **_: iter([{"Summaries": summaries}]))
                return SimpleNamespace(get_paginator=lambda _: pages)

            return SimpleNamespace(client=client)
        if role_arn.split(":")[4] == self.member:
            raise client_error("AccessDenied", "AssumeRole")
        return object()


async def test_3a_3_a_secret_changed_during_the_check_is_kept(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, queued
) -> None:  # type: ignore[no-untyped-def]
    """The lazy KMS re-encryption is stored only while the row still holds the ciphertext
    that was decrypted, the first transaction's. A secret changed while AWS answered (a
    reconnect) is kept, not overwritten with the re-encrypted old one. (The newer secret is a
    real ciphertext: the suite shares its database, and the re-encryption job's test counts
    every legacy secret that does not decrypt.)"""
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    gate = Gate()
    service.set_session_factory(GatedFactory(World(), gate))
    real = service.get_encryptor()
    newer = real.encrypt("a-newer-external-id", uuid.UUID(tenant))

    class Legacy:
        def decrypt(self, ciphertext: bytes, tenant_id: uuid.UUID) -> str:
            return real.decrypt(ciphertext, tenant_id)

        def encrypt(self, plaintext: str, tenant_id: uuid.UUID) -> bytes:
            return b"UPGRADED-FROM-THE-OLD-SECRET"

        def needs_upgrade(self, ciphertext: bytes) -> bool:
            return True

    monkeypatch.setattr(service, "get_encryptor", lambda: Legacy())
    try:
        task = asyncio.create_task(
            client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
        )
        try:
            assert await asyncio.to_thread(gate.entered.wait, WAIT_S), "no AssumeRole was made"
            owner_sql(
                "UPDATE cloud_connection SET external_id_enc = %s WHERE id = %s",
                newer,
                connection,
            )
        finally:
            gate.go.set()
        r = await task
    finally:
        service.set_session_factory(None)
    assert r.status_code == 202, r.text
    stored = owner_sql("SELECT external_id_enc FROM cloud_connection WHERE id = %s", connection)
    assert bytes(stored[0][0]) == newer


async def test_3a_3_the_scans_kms_calls_use_the_bounded_client(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, aws_world, queued
) -> None:  # type: ignore[no-untyped-def]
    """The scan's KMS calls (here the lazy re-encryption of a pre-KMS secret, a new data key)
    go through a KMS client with ``CHECK_CONFIG`` (two attempts, short timeouts), not the
    jobs' ``CLIENT_CONFIG`` (8 attempts, 60 s): a KMS outage cannot pile up abandoned threads
    behind the request's deadline."""
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    legacy = service.get_encryptor()  # the tests' local key wrote the stored secret
    key = os.urandom(32)
    asked: list[tuple[str, Any]] = []

    class Kms:
        def generate_data_key(self, **_: Any) -> dict[str, bytes]:
            return {"Plaintext": key, "CiphertextBlob": b"data-key-under-kms"}

        def decrypt(self, **_: Any) -> dict[str, bytes]:
            return {"Plaintext": key}

    class Broker(FakeFactory):
        def broker_client(self, svc: str, region: str, config: Any = aws.CLIENT_CONFIG) -> Kms:
            asked.append((svc, config))
            return Kms()

    service.set_session_factory(Broker(aws_world))
    encryptor = crypto.KmsEnvelopeEncryptor("alias/test", crypto._broker_kms_client, legacy=legacy)
    monkeypatch.setattr(service, "get_encryptor", lambda: encryptor)
    r = await client.post(f"/v1/tenants/{tenant}/connections/{connection}/scan", headers=headers)
    assert r.status_code == 202, r.text
    assert asked == [("kms", aws.CHECK_CONFIG)]
    stored = owner_sql("SELECT external_id_enc FROM cloud_connection WHERE id = %s", connection)
    assert not encryptor.needs_upgrade(bytes(stored[0][0]))  # stored under KMS


async def test_3a_3_a_payers_rollout_is_read_outside_and_explained_inside(
    client: AsyncClient, login, owner_sql: Sql, queued, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """For a payer, the member rollout is read with the request's connection given back, with
    the bounded config; when that read hangs past the deadline the member's answer explains
    it from the audit log, read in the second transaction."""
    tenant, connection, _, headers = await setup(client, login, owner_sql)
    owner_sql(
        "UPDATE cloud_connection SET stack_name = %s, account_type = 'management' WHERE id = %s",
        aws.ACCESS_STACK_NAME,
        connection,
    )
    scan = f"/v1/tenants/{tenant}/connections/{connection}/scan"
    gate = Gate()
    payer = PayerFactory("555555555555", hang=gate)
    service.set_session_factory(payer)
    try:
        task = asyncio.create_task(client.post(scan, headers=headers))
        seen = await while_outside(gate, owner_sql)
        r = await task
        assert seen == NOTHING_HELD
        assert r.status_code == 202, r.text
        [member] = [a for a in r.json()["accounts"] if a["awsAccountId"] == "555555555555"]
        assert member["access"] is False and "adding" in member["rollout"]
        assert payer.configs and all(c is aws.CHECK_CONFIG for c in payer.configs)

        hung = Gate()
        service.set_session_factory(PayerFactory("555555555555", hang=hung))
        monkeypatch.setattr(connection_routes, "CHECK_DEADLINE_S", 0.5)
        try:
            r = await client.post(scan, headers=headers)
        finally:
            hung.go.set()
    finally:
        service.set_session_factory(None)
    assert r.status_code == 202, r.text
    [member] = [a for a in r.json()["accounts"] if a["awsAccountId"] == "555555555555"]
    assert member["error"] == "AccessDenied"
    assert member["rollout"] == (
        "Cloudoptics could not read the rollout to member accounts (Timeout)."
    )


# --- failures map to the answers that already exist, logged by type only --------------------


class Hangs:
    async def send(self, email: Email) -> None:
        await asyncio.sleep(WAIT_S)


class Breaks:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def send(self, email: Email) -> None:
        raise self.exc


POSTMARK_WORDS = "Invalid 'To' address: 'someone@example.com'"


@pytest.mark.parametrize(
    "mailer",
    [
        Hangs(),
        Breaks(EmailError(f"postmark_422: {POSTMARK_WORDS}")),
        Breaks(RuntimeError(POSTMARK_WORDS)),
    ],
    ids=["hangs", "refused", "broken"],
)
async def test_3a_3_an_email_that_fails_or_hangs_answers_not_sent_and_logs_its_type_only(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, caplog, no_mailer, mailer: Any
) -> None:  # type: ignore[no-untyped-def]
    tenant, headers = await workspace(client, login, "Fails Ltd")
    monkeypatch.setattr(email_module, "SEND_TIMEOUT_S", 0.2)
    set_mailer(mailer)
    caplog.set_level(logging.WARNING)
    started = time.monotonic()
    invited = await client.post(
        f"/v1/tenants/{tenant}/invites",
        json={"email": f"x-{uuid.uuid4().hex[:6]}@example.com", "role": "viewer"},
        headers=headers,
    )
    handed = await send_connect_invite(client, tenant, headers)
    took = time.monotonic() - started
    assert invited.status_code == 201 and invited.json()["emailSent"] is False
    assert handed.status_code == 201 and handed.json()["emailSent"] is False
    assert owner_sql("SELECT email_sent FROM connect_invite WHERE tenant_id = %s", tenant) == [
        (False,)
    ]
    assert took < 5
    logged = [r.getMessage() for r in caplog.records if "not sent" in r.getMessage()]
    assert len(logged) == 2, logged
    kind = "TimeoutError" if isinstance(mailer, Hangs) else type(mailer.exc).__name__
    for line in logged:
        assert line.endswith(kind) and tenant in line, line
    text_logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "someone@example.com" not in text_logged and "postmark_422" not in text_logged
    assert all(r.exc_info is None for r in caplog.records if "not sent" in r.getMessage())


# --- the second transaction's tenant context ------------------------------------------------


def resize_pool(monkeypatch, size: int, timeout: float | None = None) -> None:  # type: ignore[no-untyped-def]
    settings = get_settings()
    monkeypatch.setattr(settings, "db_pool_size", size)
    monkeypatch.setattr(settings, "db_max_overflow", 0)
    if timeout is not None:
        monkeypatch.setattr(settings, "db_pool_timeout", timeout)
    for cached in (db.get_engine, db.get_sessionmaker):
        cached.cache_clear()


async def restore_pool() -> None:
    await db.get_engine().dispose()
    for cached in (db.get_engine, db.get_sessionmaker):
        cached.cache_clear()


@pytest.fixture
async def one_connection(monkeypatch) -> AsyncIterator[None]:  # type: ignore[no-untyped-def]
    """The request pool cut to one connection: a second transaction always reuses the
    connection another request's transaction just gave back."""
    resize_pool(monkeypatch, 1)
    yield
    await restore_pool()


@pytest.fixture
async def small_pool(monkeypatch) -> AsyncIterator[int]:  # type: ignore[no-untyped-def]
    """Three request connections, a wait of 0.5 s for one: a test can fill the pool."""
    resize_pool(monkeypatch, 3, timeout=0.5)
    yield 3
    await restore_pool()


async def test_3a_3_each_second_transaction_sees_only_its_own_workspace(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, no_mailer, one_connection
) -> None:  # type: ignore[no-untyped-def]
    """Two workspaces' sends in parallel on a pool of one connection: both are stopped in
    their email at once (each gave the one connection back), then each second transaction
    runs on the connection the other request used, and sees only its own workspace's rows."""
    from test_invites import Outbox

    a, a_headers = await workspace(client, login, "Alpha Ltd")
    b, b_headers = await workspace(client, login, "Beta Ltd")
    set_mailer(Outbox())
    for tenant, headers in ((a, a_headers), (b, b_headers)):  # each has a row to (not) see
        assert (await send_connect_invite(client, tenant, headers)).status_code == 201

    gate = Gate(calls=2)
    set_mailer(GatedOutbox(gate))
    real = db.resume
    seen: list[tuple[str, set[str], str]] = []

    async def watched(session: Any) -> None:
        await real(session)
        tenants = await session.execute(text("SELECT DISTINCT tenant_id FROM connect_invite"))
        setting = await session.execute(text("SELECT current_setting('app.tenant_id', true)"))
        pid = await session.execute(text("SELECT pg_backend_pid()"))
        seen.append((setting.scalar_one(), {str(t) for (t,) in tenants}, str(pid.scalar_one())))

    monkeypatch.setattr(db, "resume", watched)
    try:
        tasks = [
            asyncio.create_task(send_connect_invite(client, a, a_headers)),
            asyncio.create_task(send_connect_invite(client, b, b_headers)),
        ]
        assert await asyncio.to_thread(gate.entered.wait, WAIT_S)
        assert database_now(owner_sql) == NOTHING_HELD  # both stopped, nothing held
        gate.go.set()
        answers = await asyncio.gather(*tasks)
    finally:
        gate.go.set()
    assert [r.status_code for r in answers] == [201, 201]
    assert [r.json()["emailSent"] for r in answers] == [True, True]
    assert sorted((s, t) for s, t, _ in seen) == sorted([(a, {a}), (b, {b})])
    assert len({pid for _, _, pid in seen}) == 1  # one connection served both


async def test_3a_3_a_released_session_refuses_every_query_not_only_the_first(app) -> None:  # type: ignore[no-untyped-def]
    """Between release and resume every way to the database is refused, every time: a
    refusal caught and ignored leaves no connection open (one with no tenant context, held
    through the outside call), and the next query is refused again. Resume then works."""
    engine = db.get_engine()
    request = SimpleNamespace(state=SimpleNamespace(), scope={}, method="POST")
    tenant = uuid.uuid4()
    async with db.get_sessionmaker()() as session:
        session.info[db.REQUEST_KEY] = request
        await db.scope(session, user_id=uuid.uuid4(), tenant_id=tenant)
        await db.release(session)
        for attempt in (
            lambda: session.execute(text("SELECT 1")),
            lambda: session.scalar(text("SELECT 1")),
            lambda: session.connection(),
            lambda: session.execute(text("SELECT 1")),
        ):
            with pytest.raises(db.ConnectionReleasedError):
                await attempt()
            assert engine.pool.checkedout() == 0
        await db.resume(session)
        assert engine.pool.checkedout() == 1
        context = await session.scalar(text("SELECT current_setting('app.tenant_id', true)"))
        assert context == str(tenant)
        await session.rollback()
    assert engine.pool.checkedout() == 0


async def pollute(engine: Any, tenant: uuid.UUID) -> int:
    """Leave a session-level tenant on a pooled connection (no code does this); its pid."""
    async with engine.connect() as conn:
        await conn.execute(
            text("SELECT set_config('app.tenant_id', :t, false)"), {"t": str(tenant)}
        )
        await conn.commit()
        return int((await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def test_3a_3_the_checkout_check_lends_an_idle_connection(app) -> None:  # type: ignore[no-untyped-def]
    """The leftover-settings check runs with autocommit on and puts it back, as SQLAlchemy's
    own pre-ping does (``do_ping``), so the connection a pool lends has no transaction open:
    psycopg reports it IDLE, and the caller may still choose its isolation level (AUTOCOMMIT
    included), which psycopg refuses inside a transaction ("can't change 'autocommit' now")."""
    import psycopg

    engine = db.get_engine()
    await engine.dispose()
    for _ in range(2):  # a new connection, then the pooled one
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            status = raw.driver_connection.info.transaction_status
            assert psycopg.pq.TransactionStatus(status).name == "IDLE"
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            one = (await conn.execute(text("SELECT 1"))).scalar_one()
            assert one == 1
    async with engine.connect() as conn:
        raw = await conn.get_raw_connection()
        assert raw.driver_connection.autocommit is False  # put back for the next borrower
    await engine.dispose()


async def test_3a_3_a_connection_that_carries_a_context_is_never_handed_out(
    app, one_connection, caplog
) -> None:  # type: ignore[no-untyped-def]
    """Every checkout, a request's first transaction as well as its second (3a-HOLD-2): a
    pooled connection still carrying a tenant (a session-level setting no code should make)
    is never used; the pool drops it and hands out a fresh one, which carries only the
    request's own context. Logged at ERROR with the setting's name, never its value."""
    caplog.set_level(logging.ERROR, logger="cloudoptics.platform.db")
    engine = db.get_engine()
    stranger = uuid.uuid4()
    request = SimpleNamespace(state=SimpleNamespace(), scope={}, method="POST")
    own = uuid.uuid4()
    for second in (False, True):
        async with db.get_sessionmaker()() as session:
            session.info[db.REQUEST_KEY] = request
            if second:
                await db.scope(session, user_id=uuid.uuid4(), tenant_id=own)
                await db.release(session)
            polluted = await pollute(engine, stranger)
            if second:
                await db.resume(session)
            else:
                await db._take_connection(session)
                await db.scope(session, user_id=uuid.uuid4(), tenant_id=own)
            pid, context = (
                await session.execute(
                    text("SELECT pg_backend_pid(), current_setting('app.tenant_id', true)")
                )
            ).one()
            assert pid != polluted
            assert context == str(own)
            await session.rollback()
    said = [r for r in caplog.records if r.name == "cloudoptics.platform.db"]
    assert [(r.levelno, r.getMessage()) for r in said] == [
        (logging.ERROR, "a pooled connection still carried context settings: app.tenant_id")
    ] * 2
    assert not any(str(stranger) in r.getMessage() for r in said)
    # The pool's connection now carries nothing.
    async with engine.connect() as conn:
        left = await conn.execute(text("SELECT current_setting('app.tenant_id', true)"))
        assert left.scalar_one() in ("", None)
    await engine.dispose()


def test_3a_3_the_leftover_check_covers_every_setting_the_policies_read() -> None:
    import re
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    read = {
        m
        for f in migrations.glob("*.py")
        for m in re.findall(r"current_setting\('(app\.[a-z_]+)'", f.read_text(encoding="utf-8"))
    }
    assert read and read <= set(db.CONTEXT_SETTINGS)


async def test_3a_3_both_waits_for_a_connection_count_in_db_wait(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """``Server-Timing: db-wait`` stays one header: the sum of the request's two waits, so a
    second transaction queued behind busy requests shows there (ADR-029 §9). The first wait
    is held to 0.3 s and the second to 0.5 s: the header says at least 0.8 s, more than
    either wait alone."""
    tenant, headers = await workspace(client, login, "Timing Ltd")
    gate = Gate()
    set_mailer(GatedOutbox(gate))
    settings = get_settings()
    engine = db.get_engine()

    async def hold() -> list[Any]:
        return [
            await engine.connect() for _ in range(settings.db_pool_size + settings.db_max_overflow)
        ]

    held = await hold()
    task = asyncio.create_task(send_connect_invite(client, tenant, headers))
    try:
        await asyncio.sleep(0.3)  # the first transaction waits behind every held connection
        for conn in held:
            await conn.close()
        assert await asyncio.to_thread(gate.entered.wait, WAIT_S)
        held = await hold()
        gate.go.set()
        await asyncio.sleep(0.5)  # and so does the second
        for conn in held:
            await conn.close()
        r = await task
    finally:
        gate.go.set()
    assert r.status_code == 201, r.text
    [timing] = r.headers.get_list("server-timing")
    assert timing.startswith("db-wait;dur=")
    assert float(timing.split("=", 1)[1]) >= 750


def db_wait_ms(response: Any) -> float:
    [timing] = response.headers.get_list("server-timing")
    assert timing.startswith("db-wait;dur="), timing
    return float(timing.removeprefix("db-wait;dur="))


async def test_3a_3_a_failed_wait_for_a_connection_still_counts_in_db_wait(
    client: AsyncClient, login, owner_sql: Sql, no_mailer, small_pool: int
) -> None:  # type: ignore[no-untyped-def]
    """A wait that ends in the pool's timeout still counts in ``db-wait``: the person waited
    for it. Both the connect invite answered after a busy second transaction and a plain
    "busy" 503 report at least the pool's timeout (0.5 s here), in one header."""
    tenant, headers = await workspace(client, login, "Waited Ltd")
    r, _ = await full_after_the_send(
        small_pool, lambda: send_connect_invite(client, tenant, headers)
    )
    assert r.status_code == 201, r.text
    assert db_wait_ms(r) >= 500

    engine = db.get_engine()
    held = [await engine.connect() for _ in range(small_pool)]
    try:
        r = await client.get(f"/v1/tenants/{tenant}/connect-invites", headers=headers)
    finally:
        for conn in held:
            await conn.close()
    assert r.status_code == 503, r.text
    assert db_wait_ms(r) >= 500


async def test_3a_3_a_support_sessions_second_transaction_stays_read_only(
    app, one_connection
) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.support import service as support

    async with db.get_sessionmaker()() as session:
        await db.scope(session, user_id=uuid.uuid4(), tenant_id=uuid.uuid4())
        await support.make_read_only(session)
        await db.release(session)
        await db.resume(session)
        mode = await session.execute(text("SHOW transaction_read_only"))
        assert mode.scalar_one() == "on"


# --- 3a-HOLD-2: the split cost data check (costmap/split_data.py check_now) ----------------


async def split_workspace(client: AsyncClient, login, owner_sql: Sql, monkeypatch) -> Any:  # type: ignore[no-untyped-def]
    from test_costmap_cost_routes import workspace as map_workspace
    from test_costmap_split_data import EXPORT_ARN

    from cloudoptics.costmap import split_data

    w = await map_workspace(client, login, owner_sql, "three_tier", None)
    owner_sql(
        "UPDATE cloud_connection SET cur_export_arn = %s, role_arn = %s WHERE id = %s",
        EXPORT_ARN,
        "arn:aws:iam::111122223333:role/CloudopticsBillingReader",
        w.connection,
    )
    monkeypatch.setattr(get_settings(), "costmap_split_offer", True)
    recosted: list[tuple[str, Any, dict[str, int]]] = []

    async def recost(tenant_id: uuid.UUID, connection_id: uuid.UUID) -> None:
        # What costing would read when queued, and what the app holds meanwhile.
        seen = split_stored(owner_sql, connection_id), database_now(owner_sql)
        recosted.append((str(connection_id), *seen))

    monkeypatch.setattr(split_data, "_start_cost", recost)
    return w, recosted


def split_stored(owner_sql: Sql, connection: Any) -> tuple[Any, ...]:
    [row] = owner_sql(
        "SELECT split_export, split_checked_at IS NOT NULL FROM cloud_connection WHERE id = %s",
        str(connection),
    )
    return tuple(row)


async def test_3a_3_the_split_data_check_reads_aws_with_no_connection_held(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """``POST …/map/split-data/{id}/check``: the request reads the connection, commits and
    gives its connection back; the External ID, AssumeRole and GetExport run with nothing
    held, each AWS call bounded (``CHECK_CONFIG``); the result is stored in the request's
    second transaction, the map's recost is queued after its commit, and the answer is as
    before."""
    from test_costmap_split_data import Billing, Factory

    w, recosted = await split_workspace(client, login, owner_sql, monkeypatch)
    gate = Gate()
    billing = Billing()

    class Gated(Factory):
        def assume(self, role_arn: str, external_id: str, name: str, **kwargs: Any) -> Any:
            gate.stop()
            return super().assume(role_arn, external_id, name, **kwargs)

    service.set_session_factory(Gated(billing))
    try:
        before = split_stored(owner_sql, w.connection)
        task = asyncio.create_task(
            client.post(f"{w.base}/split-data/{w.connection}/check", headers=w.headers)
        )
        seen = await while_outside(
            gate, owner_sql, lambda: {"stored": split_stored(owner_sql, w.connection)}
        )
        r = await task
    finally:
        service.set_session_factory(None)
    assert seen == {**NOTHING_HELD, "stored": before}
    assert r.status_code == 200, r.text
    assert (r.json()["export"], r.json()["state"]) == ("on", "waiting")
    assert split_stored(owner_sql, w.connection) == ("on", True)
    assert billing.configs == [("sts", aws.CHECK_CONFIG), ("exports", aws.CHECK_CONFIG)]
    # The map is costed again once the new value is committed (``jobs.start_cost``), with no
    # row lock held while the job is queued.
    assert recosted == [(str(w.connection), ("on", True), NOTHING_HELD)]


async def test_3a_3_aws_that_never_answers_the_split_data_check_is_unknown_not_held(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, caplog
) -> None:  # type: ignore[no-untyped-def]
    """Past ``CHECK_DEADLINE_S`` the export is ``unknown`` (as botocore's own timeouts were),
    stored, and logged with the connection and ``Timeout`` only."""
    from test_costmap_split_data import Billing, Factory

    from cloudoptics.costmap import split_data

    caplog.set_level(logging.WARNING, logger="cloudoptics.costmap.split_data")
    w, _ = await split_workspace(client, login, owner_sql, monkeypatch)
    hung = Gate()

    class Hangs(Factory):
        def assume(self, role_arn: str, external_id: str, name: str, **kwargs: Any) -> Any:
            hung.stop()
            return super().assume(role_arn, external_id, name, **kwargs)

    service.set_session_factory(Hangs(Billing()))
    monkeypatch.setattr(split_data, "CHECK_DEADLINE_S", 0.5)
    started = time.monotonic()
    try:
        r = await client.post(f"{w.base}/split-data/{w.connection}/check", headers=w.headers)
    finally:
        hung.go.set()
        service.set_session_factory(None)
    assert time.monotonic() - started < 5
    assert r.status_code == 200, r.text
    assert r.json()["export"] == "unknown"
    assert split_stored(owner_sql, w.connection) == ("unknown", True)
    said = [r.getMessage() for r in caplog.records if r.name == "cloudoptics.costmap.split_data"]
    assert said == [f"costmap split data: connection {w.connection} export check (Timeout)"]


# --- 3a-HOLD-2: emails that followed a lock (db.after_commit) -------------------------------


class Kept:
    """A mailer that keeps what it was given (the emails before the gated one)."""

    def __init__(self) -> None:
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        self.sent.append(email)


async def expired_invite(
    client: AsyncClient, tenant: str, headers: dict[str, str], owner_sql: Sql
) -> tuple[str, str]:
    """An open connect invite past its expiry: its id and the address it went to."""
    set_mailer(Kept())
    r = await send_connect_invite(client, tenant, headers)
    assert r.status_code == 201, r.text
    owner_sql(
        "UPDATE connect_invite SET expires_at = now() - interval '1 minute' WHERE id = %s",
        r.json()["id"],
    )
    return str(r.json()["id"]), str(r.json()["email"])


class GatedFor(GatedOutbox):
    """Stops only the email about ``needle``: the sweep settles every workspace's invites, so
    other tests' expired ones may be emailed in the same run."""

    def __init__(self, gate: Gate, needle: str) -> None:
        super().__init__(gate)
        self.needle = needle

    async def send(self, email: Email) -> None:
        if self.needle in email.subject:
            await self.gate.astop()
        self.sent.append(email)


def invite_outcome(owner_sql: Sql, invite: str) -> dict[str, Any]:
    return {
        "told": owner_sql(
            "SELECT expiry_notified_at IS NOT NULL FROM connect_invite WHERE id = %s", invite
        )[0][0],
        "audited": owner_sql(
            "SELECT count(*) FROM audit_log WHERE target_id = %s "
            "AND action = 'connect_invite.expired'",
            invite,
        )[0][0],
        "logged": owner_sql(
            "SELECT count(*) FROM notification WHERE dedupe_key = %s",
            f"connect_invite:{invite}:expired",
        )[0][0],
    }


async def test_3a_3_a_connect_invites_outcome_email_goes_out_after_the_commit(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """``handoff.settle`` (listing invites settles each open one; the 15-minute sweep too):
    the expiry, its audit row and the invite row's update commit first, which releases the
    row and the audit chain's lock and gives the connection back; then the email to the
    sender; then its email-log line, in a second transaction. The answer is unchanged."""
    tenant, headers = await workspace(client, login, "Lapsed Ltd")
    from cloudoptics.connectors import handoff

    for settle in ("list", "sweep"):
        invite, invitee = await expired_invite(client, tenant, headers, owner_sql)
        gate = Gate()
        outbox = GatedFor(gate, invitee)
        set_mailer(outbox)
        call = (
            client.get(f"/v1/tenants/{tenant}/connect-invites", headers=headers)
            if settle == "list"
            else handoff.sweep()
        )
        task = asyncio.create_task(call)
        seen = await while_outside(
            gate, owner_sql, lambda invite=invite: invite_outcome(owner_sql, invite)
        )
        done = await task
        assert seen == {**NOTHING_HELD, "told": True, "audited": 1, "logged": 0}, settle
        assert invite_outcome(owner_sql, invite) == {"told": True, "audited": 1, "logged": 1}
        [email] = [e for e in outbox.sent if invitee in e.subject]
        assert email.tag == "connect-invite-expired"
        if settle == "list":
            assert done.status_code == 200, done.text
            assert {i["id"]: i["status"] for i in done.json()}[invite] == "expired"
        else:
            assert done >= 1
    statuses = owner_sql(
        "SELECT DISTINCT status FROM notification WHERE tenant_id = %s "
        "AND kind = 'connect_invite_expired'",
        tenant,
    )
    assert statuses == [("sent",)]


async def test_3a_3_an_outcome_whose_record_finds_the_pool_full_is_logged_with_its_ids(
    client: AsyncClient, login, owner_sql: Sql, no_mailer, small_pool: int, caplog
) -> None:  # type: ignore[no-untyped-def]
    """The outcome email went out, then its second transaction found the pool full: the
    answer stands, the email-log line is missing (as after a crash), nothing is sent twice,
    and the warning names the invite and the tenant with the exception's type, never an
    address (ADR-029 §8)."""
    caplog.set_level(logging.WARNING, logger="cloudoptics.platform.db")
    tenant, headers = await workspace(client, login, "Busy Record Ltd")
    invite, invitee = await expired_invite(client, tenant, headers, owner_sql)
    engine = db.get_engine()
    held: list[Any] = []

    class FillsThePool(Kept):
        async def send(self, email: Email) -> None:
            self.sent.append(email)
            if invitee in email.subject:
                held.extend([await engine.connect() for _ in range(small_pool)])

    mailer = FillsThePool()
    set_mailer(mailer)
    try:
        r = await client.get(f"/v1/tenants/{tenant}/connect-invites", headers=headers)
    finally:
        for conn in held:
            await conn.close()
    assert r.status_code == 200, r.text
    assert invite_outcome(owner_sql, invite) == {"told": True, "audited": 1, "logged": 0}
    r = await client.get(f"/v1/tenants/{tenant}/connect-invites", headers=headers)
    assert r.status_code == 200, r.text
    owner_sql("UPDATE connect_invite SET revoked_at = now() WHERE id = %s", invite)
    assert len([e for e in mailer.sent if invitee in e.subject]) == 1
    [said] = [r.getMessage() for r in caplog.records if "after-commit" in r.getMessage()]
    assert f"invite {invite}" in said and f"tenant {tenant}" in said, said
    assert said.endswith(": TimeoutError") and "@" not in said, said  # the pool's timeout


async def test_3a_3_an_outcome_that_rolls_back_sends_nothing(
    client: AsyncClient, login, owner_sql: Sql, no_mailer, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """The email is queued with the outcome and runs only after the commit: a request that
    fails after settling (here the list's final read) rolls the outcome back and sends no
    email, where before the email had already gone."""
    from cloudoptics.connectors import handoff

    tenant, headers = await workspace(client, login, "Rolled Back Ltd")
    invite, _ = await expired_invite(client, tenant, headers, owner_sql)
    kept = Kept()
    set_mailer(kept)

    def broken(row: Any) -> Any:
        raise RuntimeError("the answer could not be made")

    monkeypatch.setattr(handoff, "_model", broken)
    try:
        r = await client.get(f"/v1/tenants/{tenant}/connect-invites", headers=headers)
        assert r.status_code == 500
    except RuntimeError:
        pass  # the test client re-raises the app's error
    assert kept.sent == []
    assert invite_outcome(owner_sql, invite) == {"told": False, "audited": 0, "logged": 0}
    # Revoked, so no later sweep (another test's) settles and emails it.
    owner_sql("UPDATE connect_invite SET revoked_at = now() WHERE id = %s", invite)


async def test_3a_3_the_support_grant_email_goes_out_after_the_commit(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """``POST /v1/support/access``: the grant and its audit row commit (the chain's lock
    released, the connection given back), then the email to the workspace's admins, then its
    email-log line in a second transaction with the request's tenant scope."""
    from test_support_access import BASE, JUSTIFICATION
    from test_support_access import workspace as support_workspace

    settings = get_settings()
    staff_email = f"support-{uuid.uuid4().hex[:6]}@cloudoptics.example"
    old = settings.platform_admin_emails
    settings.platform_admin_emails = staff_email
    try:
        tenant, _, admin = await support_workspace(client, login)
        staff = await login(staff_email, mfa=True)
        gate = Gate()
        outbox = GatedOutbox(gate)
        set_mailer(outbox)

        def committed() -> dict[str, Any]:
            return {
                "granted": owner_sql(
                    "SELECT count(*) FROM support_access_grant WHERE tenant_id = %s", tenant
                )[0][0],
                "audited": owner_sql(
                    "SELECT count(*) FROM audit_log WHERE tenant_id = %s "
                    "AND action = 'support_access.granted'",
                    tenant,
                )[0][0],
                "logged": owner_sql(
                    "SELECT count(*) FROM notification WHERE tenant_id = %s "
                    "AND kind = 'support_access'",
                    tenant,
                )[0][0],
            }

        body = {"tenantId": tenant, "justification": JUSTIFICATION, "ticketRef": "SUP-9"}
        task = asyncio.create_task(client.post(BASE, json=body, headers=staff))
        seen = await while_outside(gate, owner_sql, committed)
        r = await task
    finally:
        settings.platform_admin_emails = old
    assert seen == {**NOTHING_HELD, "granted": 1, "audited": 1, "logged": 0}
    assert r.status_code == 201, r.text
    assert committed() == {"granted": 1, "audited": 1, "logged": 1}
    [email] = outbox.sent
    assert email.to == [admin]
    logged = owner_sql(
        "SELECT status FROM notification WHERE tenant_id = %s AND kind = 'support_access'", tenant
    )
    assert logged == [("sent",)]


async def report_workspace(client: AsyncClient, login, owner_sql: Sql) -> Any:  # type: ignore[no-untyped-def]
    """A workspace with September's bills and two recipients (its admin, an extra address)."""
    from datetime import date, timedelta

    from test_anomalies import cost
    from test_budgets import workspace as budget_workspace

    tenant, admin, connection = await budget_workspace(client, login, owner_sql)
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tenant["id"])
    for i in range(30):
        cost(owner_sql, tenant, connection, date(2026, 9, 1) + timedelta(days=i), 10)
    r = await client.put(
        f"/v1/tenants/{tenant['id']}/reports/settings",
        json={"emails": ["board@example.com"]},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    return tenant["id"], admin


def report_state(owner_sql: Sql, tenant: str) -> dict[str, Any]:
    return {
        "stored": owner_sql("SELECT count(*) FROM monthly_report WHERE tenant_id = %s", tenant)[0][
            0
        ],
        "logged": owner_sql(
            "SELECT count(*) FROM notification WHERE tenant_id = %s AND kind = 'monthly_report'",
            tenant,
        )[0][0],
        "audited": owner_sql(
            "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action = 'report.sent'",
            tenant,
        )[0][0],
    }


async def test_3a_3_the_monthly_reports_emails_go_out_after_the_report_row_is_released(
    client: AsyncClient, login, owner_sql: Sql, no_mailer
) -> None:  # type: ignore[no-untyped-def]
    """``POST …/reports/{month}/send`` and the monthly job: the report is stored (its row
    locked by the upsert) and commits, with each email's line claimed ``sending`` (ADR-038
    §8); then its emails go out at once, both recipients' sends in flight together (the gate
    opens only when both arrived); then the outcomes and, for the route, the audit row saying
    how many went out."""
    from datetime import UTC, datetime

    from cloudoptics.reporting import monthly

    tenant, admin = await report_workspace(client, login, owner_sql)
    gate = Gate(calls=2)
    outbox = GatedOutbox(gate)
    set_mailer(outbox)
    task = asyncio.create_task(
        client.post(f"/v1/tenants/{tenant}/reports/2026-09/send", headers=admin)
    )
    seen = await while_outside(
        gate,
        owner_sql,
        lambda: {
            **report_state(owner_sql, tenant),
            "statuses": owner_sql(
                "SELECT status FROM notification WHERE tenant_id = %s AND kind = 'monthly_report'",
                tenant,
            ),
        },
    )
    r = await task
    # Each email's line is claimed ``sending`` before Postmark is called.
    assert seen == {
        **NOTHING_HELD,
        "stored": 1,
        "logged": 2,
        "audited": 0,
        "statuses": [("sending",), ("sending",)],
    }
    assert r.status_code == 200, r.text
    assert (r.json()["sentTo"], r.json()["heldBack"]) == (2, 0)
    assert report_state(owner_sql, tenant) == {"stored": 1, "logged": 2, "audited": 1}
    [after] = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id = %s AND action = 'report.sent'", tenant
    )[0]
    assert after == {"sentTo": 2, "heldBack": 0}
    # The job: the report is stored already; this month's emails are "done", so they are
    # logged as not yet sent first, to be sent again.
    owner_sql(
        "UPDATE notification SET status = 'failed' WHERE tenant_id = %s "
        "AND kind = 'monthly_report'",
        tenant,
    )
    owner_sql("DELETE FROM monthly_report WHERE tenant_id = %s", tenant)
    gate = Gate(calls=2)
    outbox = GatedOutbox(gate)
    set_mailer(outbox)
    due = datetime(2026, 10, 5, 5, 30, tzinfo=UTC)  # 06:30 in Lagos, the third working day
    job = asyncio.create_task(monthly.send_due(uuid.UUID(tenant), due))
    seen = await while_outside(gate, owner_sql, lambda: report_state(owner_sql, tenant))
    assert await job == 2
    assert seen == {**NOTHING_HELD, "stored": 1, "logged": 2, "audited": 1}
    statuses = owner_sql(
        "SELECT status FROM notification WHERE tenant_id = %s AND kind = 'monthly_report'",
        tenant,
    )
    assert statuses == [("sent",), ("sent",)]


# --- 3a-HOLD-2: KMS on a data-key cache miss (connectors/crypto.py ready) -------------------


class CountingKms:
    """KMS that hands out one data key and counts its calls."""

    def __init__(self) -> None:
        self.key = os.urandom(32)
        self.calls: list[Any] = []

    def generate_data_key(self, **_: Any) -> dict[str, bytes]:
        self.calls.append("GenerateDataKey")
        return {"Plaintext": self.key, "CiphertextBlob": b"edk-1"}

    def decrypt(self, **kw: Any) -> dict[str, bytes]:
        self.calls.append(("Decrypt", kw["CiphertextBlob"]))
        return {"Plaintext": self.key}


def test_3a_3_ready_fetches_only_the_data_keys_the_caches_lack() -> None:
    """``missing`` says whether encrypting or decrypting would call KMS now or within
    ``READY_MARGIN_S``; ``warm`` makes exactly those calls, so what follows is served from the
    caches."""
    kms = CountingKms()
    now = [0.0]
    tenant = uuid.uuid4()

    def encryptor() -> crypto.KmsEnvelopeEncryptor:
        return crypto.KmsEnvelopeEncryptor(
            "alias/t", lambda: kms, cache_seconds=300, max_uses=5, clock=lambda: now[0]
        )

    enc = encryptor()
    assert enc.missing(tenant, encrypting=True)
    enc.warm(tenant, encrypting=True)
    assert kms.calls == ["GenerateDataKey"]
    assert not enc.missing(tenant, encrypting=True)
    sealed = enc.encrypt("the external id", tenant)
    assert kms.calls == ["GenerateDataKey"]  # served from the cache
    assert not enc.missing(tenant, [sealed])  # the key that wrote it reads it
    # Another process: nothing cached. One Decrypt of the data key, then none.
    other = encryptor()
    assert other.missing(tenant, [sealed, sealed])
    other.warm(tenant, [sealed, sealed])
    assert kms.calls == ["GenerateDataKey", ("Decrypt", b"edk-1")]
    assert other.decrypt(sealed, tenant) == "the external id"
    assert len(kms.calls) == 2
    # A key that would expire before the request uses it is fetched again.
    now[0] = 300 - crypto.READY_MARGIN_S + 1
    assert enc.missing(tenant, encrypting=True) and enc.missing(tenant, [sealed])
    assert not enc.missing(tenant, [])  # nothing to decrypt, nothing to encrypt
    now[0] = 0.0
    # A key about to be used up is replaced too (each encryption counts).
    for _ in range(3):
        enc.encrypt("x", tenant)
    assert enc.missing(tenant, encrypting=True)
    # A version 1 ciphertext (the local key) needs no KMS to read.
    assert not enc.missing(tenant, [b"\x01" + os.urandom(40)])


async def test_3a_3_kms_on_a_cache_miss_runs_with_no_connection_held(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, quick_create, fake_aws
) -> None:  # type: ignore[no-untyped-def]
    """A new link (GenerateDataKey), the stack's callback (Decrypt, before the intent's
    ``FOR UPDATE``) and a new connection (GenerateDataKey), each with nothing cached: KMS
    answers with no request connection, transaction or lock held, through the request's
    bounded client. The jobs' client is never used. KMS failing at the callback is the
    "unknown link" 404 it always was."""
    from fake_aws import healthy_clients
    from test_access_connect import account, callback_body, link_params, new_link
    from test_connections import workspace as connections_workspace

    tenant, headers = await connections_workspace(client, login)
    key = os.urandom(32)
    seen: list[tuple[str, str, dict[str, int]]] = []
    broken = [False]

    def kms(which: str) -> Any:
        class Kms:
            def generate_data_key(self, **_: Any) -> dict[str, bytes]:
                seen.append((which, "GenerateDataKey", database_now(owner_sql)))
                return {"Plaintext": key, "CiphertextBlob": b"edk-under-kms"}

            def decrypt(self, **_: Any) -> dict[str, bytes]:
                seen.append((which, "Decrypt", database_now(owner_sql)))
                if broken[0]:
                    raise client_error("KMSInternalException", "Decrypt")
                return {"Plaintext": key}

        return Kms()

    monkeypatch.setattr(crypto, "_waited_kms_client", lambda: kms("waited"))
    monkeypatch.setattr(crypto, "_broker_kms_client", lambda: kms("jobs"))
    monkeypatch.setattr(get_settings(), "kms_key_id", "alias/test")
    crypto.get_encryptor.cache_clear()
    try:
        setup = await new_link(client, tenant, headers)
        crypto.get_encryptor.cache_clear()  # a fresh process: nothing cached
        params = link_params(setup["quickCreateUrl"])
        acct = account()
        fake_aws.clients = healthy_clients(acct)
        r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
        assert r.status_code == 200, r.text
        crypto.get_encryptor.cache_clear()
        r = await client.post(
            f"/v1/tenants/{tenant}/connections",
            json={"awsAccountId": account(), "accountType": "standalone"},
            headers=headers,
        )
        assert r.status_code == 201, r.text
        crypto.get_encryptor.cache_clear()
        broken[0] = True
        body = callback_body(params, acct, requestType="Update")
        r = await client.post("/v1/cfn/callback", json=body)
        assert r.status_code == 404, r.text
    finally:
        crypto.get_encryptor.cache_clear()
    assert seen == [
        ("waited", "GenerateDataKey", NOTHING_HELD),
        ("waited", "Decrypt", NOTHING_HELD),
        ("waited", "GenerateDataKey", NOTHING_HELD),
        ("waited", "Decrypt", NOTHING_HELD),
    ]


async def test_3a_3_setup_and_map_enable_decrypt_with_the_requests_client(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, quick_create, fake_aws
) -> None:  # type: ignore[no-untyped-def]
    """Should the data key be gone from the cache between ``ready_to_read`` and the
    decryption (here: ``ready_to_read`` does nothing), the two routes still call KMS through
    the request's bounded client (``crypto.waited``), never the jobs' one."""
    from test_access_connect import account
    from test_connections import workspace as connections_workspace

    from cloudoptics.costmap import routes as map_routes

    tenant, headers = await connections_workspace(client, login)
    key = os.urandom(32)
    used: list[str] = []

    def kms(which: str) -> Any:
        class Kms:
            def generate_data_key(self, **_: Any) -> dict[str, bytes]:
                used.append(which)
                return {"Plaintext": key, "CiphertextBlob": b"edk-under-kms"}

            def decrypt(self, **_: Any) -> dict[str, bytes]:
                used.append(which)
                return {"Plaintext": key}

        return Kms()

    async def nothing(_: Any, conn: Any, __: Any) -> Any:
        return conn

    monkeypatch.setattr(crypto, "_waited_kms_client", lambda: kms("waited"))
    monkeypatch.setattr(crypto, "_broker_kms_client", lambda: kms("jobs"))
    monkeypatch.setattr(get_settings(), "kms_key_id", "alias/test")
    monkeypatch.setattr(connection_routes, "ready_to_read", nothing)
    monkeypatch.setattr(map_routes, "ready_to_read", nothing)
    try:
        crypto.get_encryptor.cache_clear()
        r = await client.post(
            f"/v1/tenants/{tenant}/connections",
            json={"awsAccountId": account(), "accountType": "standalone"},
            headers=headers,
        )
        assert r.status_code == 201, r.text
        connection = r.json()["connection"]["id"]
        owner_sql(
            "UPDATE cloud_connection SET stack_name = %s WHERE id = %s", aws.STACK_NAME, connection
        )
        used.clear()
        crypto.get_encryptor.cache_clear()
        r = await client.get(
            f"/v1/tenants/{tenant}/connections/{connection}/setup", headers=headers
        )
        assert r.status_code == 200, r.text
        crypto.get_encryptor.cache_clear()
        r = await client.post(
            f"/v1/tenants/{tenant}/connections/{connection}/map/enable", headers=headers
        )
        assert r.status_code == 200, r.text
    finally:
        crypto.get_encryptor.cache_clear()
    assert used == ["waited", "waited"]


async def test_3a_3_setup_and_map_enable_read_the_row_again_after_the_kms_wait(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, quick_create, fake_aws
) -> None:  # type: ignore[no-untyped-def]
    """While the request waits for KMS with its connection given back (``crypto.ready``),
    another admin reconnects and a new External ID is stored. The setup page and the map's
    move link show the External ID stored now, never the one read before the wait (#221
    review)."""
    from urllib.parse import unquote

    from test_access_connect import account
    from test_connections import workspace as connections_workspace

    tenant, headers = await connections_workspace(client, login)
    crypto.get_encryptor.cache_clear()
    local = crypto.get_encryptor()  # no KMS key yet: version 1 secrets, the local key
    r = await client.post(
        f"/v1/tenants/{tenant}/connections",
        json={"awsAccountId": account(), "accountType": "standalone"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    connection = r.json()["connection"]["id"]
    old = r.json()["externalId"]
    owner_sql(
        "UPDATE cloud_connection SET stack_name = %s WHERE id = %s", aws.STACK_NAME, connection
    )
    key = os.urandom(32)
    stored: list[str] = []

    def reconnect() -> None:
        """Another admin's reconnect, once per request, while this one waits for KMS."""
        if len(stored) < wanted[0]:
            new = uuid.uuid4().hex
            owner_sql(
                "UPDATE cloud_connection SET external_id_enc = %s WHERE id = %s",
                local.encrypt(new, uuid.UUID(tenant)),
                connection,
            )
            stored.append(new)

    class Kms:
        def generate_data_key(self, **_: Any) -> dict[str, bytes]:
            reconnect()
            return {"Plaintext": key, "CiphertextBlob": b"edk-under-kms"}

        def decrypt(self, **_: Any) -> dict[str, bytes]:
            reconnect()
            return {"Plaintext": key}

    wanted = [1]
    monkeypatch.setattr(crypto, "_waited_kms_client", Kms)
    monkeypatch.setattr(crypto, "_broker_kms_client", Kms)
    monkeypatch.setattr(get_settings(), "kms_key_id", "alias/test")
    try:
        crypto.get_encryptor.cache_clear()  # nothing cached: the request waits for KMS
        r = await client.get(
            f"/v1/tenants/{tenant}/connections/{connection}/setup", headers=headers
        )
        assert r.status_code == 200, r.text
        [first] = stored
        assert r.json()["externalId"] == first != old

        wanted[0] = 2
        crypto.get_encryptor.cache_clear()
        r = await client.post(
            f"/v1/tenants/{tenant}/connections/{connection}/map/enable", headers=headers
        )
        assert r.status_code == 200, r.text
        assert r.json()["link"] == "move"
        second = stored[1]
        url = unquote(r.json()["updateUrl"])
        assert f"param_ExternalId={second}" in url and first not in url
    finally:
        crypto.get_encryptor.cache_clear()


async def test_3a_3_setup_and_map_enable_read_the_external_id_with_nothing_held(
    client: AsyncClient, login, owner_sql: Sql, monkeypatch, quick_create, fake_aws
) -> None:  # type: ignore[no-untyped-def]
    """``GET …/connections/{id}/setup`` and ``POST …/map/enable`` (an older stack: the move
    link carries the External ID) on a data-key cache miss: KMS answers through the request's
    bounded client, in a thread, with no request connection, transaction or lock held. A
    secret from before KMS is rewritten under KMS (GenerateDataKey) the same way."""
    from test_access_connect import account
    from test_connections import workspace as connections_workspace

    tenant, headers = await connections_workspace(client, login)
    r = await client.post(  # the local key: a version 1 secret, rewritten on its next read
        f"/v1/tenants/{tenant}/connections",
        json={"awsAccountId": account(), "accountType": "standalone"},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    connection = r.json()["connection"]["id"]
    owner_sql(
        "UPDATE cloud_connection SET stack_name = %s WHERE id = %s", aws.STACK_NAME, connection
    )
    key = os.urandom(32)
    loop_thread = threading.get_ident()
    seen: list[tuple[str, str, dict[str, int], bool]] = []

    def kms(which: str) -> Any:
        def call(name: str) -> None:
            on_loop = threading.get_ident() == loop_thread
            seen.append((which, name, database_now(owner_sql), on_loop))

        class Kms:
            def generate_data_key(self, **_: Any) -> dict[str, bytes]:
                call("GenerateDataKey")
                return {"Plaintext": key, "CiphertextBlob": b"edk-under-kms"}

            def decrypt(self, **_: Any) -> dict[str, bytes]:
                call("Decrypt")
                return {"Plaintext": key}

        return Kms()

    monkeypatch.setattr(crypto, "_waited_kms_client", lambda: kms("waited"))
    monkeypatch.setattr(crypto, "_broker_kms_client", lambda: kms("jobs"))
    monkeypatch.setattr(get_settings(), "kms_key_id", "alias/test")
    setup_path = f"/v1/tenants/{tenant}/connections/{connection}/setup"
    try:
        crypto.get_encryptor.cache_clear()
        first = await client.get(setup_path, headers=headers)
        assert first.status_code == 200, first.text
        [(enc,)] = owner_sql(
            "SELECT external_id_enc FROM cloud_connection WHERE id = %s", connection
        )
        assert bytes(enc)[:1] == b"\x02"  # rewritten under KMS
        crypto.get_encryptor.cache_clear()  # a fresh process (or the cache's 5 minutes later)
        again = await client.get(setup_path, headers=headers)
        assert again.status_code == 200, again.text
        assert again.json()["externalId"] == first.json()["externalId"]
        crypto.get_encryptor.cache_clear()
        r = await client.post(
            f"/v1/tenants/{tenant}/connections/{connection}/map/enable", headers=headers
        )
        assert r.status_code == 200, r.text
        assert r.json()["link"] == "move"
    finally:
        crypto.get_encryptor.cache_clear()
    assert seen == [
        ("waited", "GenerateDataKey", NOTHING_HELD, False),
        ("waited", "Decrypt", NOTHING_HELD, False),
        ("waited", "Decrypt", NOTHING_HELD, False),
    ]
