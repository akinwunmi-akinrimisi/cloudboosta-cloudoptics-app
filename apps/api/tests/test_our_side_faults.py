"""A fault on Cloudoptics' side is never the customer's problem (3a-HOLD-3, ADR-029 §8).

Validation (a queued check, an admin's "Check again" and the 6-hourly health check) assumes
the customer's billing role through the broker. When AWS gives no answer about that role (our
broker's renewal refused, our credentials refused, throttled, a server error, unreachable),
nothing is decided: the connection keeps the status it had, no alert or email goes out, the
error is logged with AWS's code and the ids, and the queue retries the job within its bounds.
A denial by the customer's role is still an answer: failed, and its admins are told.

The faults are made where AWS makes them, through the real ``SessionFactory``: the process's
AssumeRole of the broker role, or the broker's AssumeRole of the customer's role.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import traceback
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from fake_aws import FakeSessionFactory, healthy_clients
from httpx import AsyncClient
from test_session_factory import BROKER, NOW, FakeSession

from cloudoptics.connectors import service
from cloudoptics.connectors.aws import SessionFactory
from cloudoptics.notifications.email import Email, set_mailer

STATE = (
    "SELECT status, health, permission_checks, last_error, last_validated_at, pending_stack "
    "FROM cloud_connection WHERE id = %s"
)


def sts_error(code: str, status: int) -> ClientError:
    """STS's answer, with the kind of message AWS writes (an ARN in it, never to be logged)."""
    return ClientError(
        {
            "Error": {
                "Code": code,
                "Message": "User: arn:aws:sts::111111111111:assumed-role/CloudopticsBroker/x "
                "is not authorized to perform: sts:AssumeRole",
            },
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "AssumeRole",
    )


class Faulty(FakeSession):
    """STS for ``SessionFactory``: the AssumeRole made by ``who`` ("process": our identity
    renewing the broker role; "broker": the broker assuming the customer's role) raises
    ``fault``; the others answer."""

    who: ClassVar[str] = "broker"
    fault: ClassVar[BaseException | None] = None
    #: Runs once, while the failing AssumeRole is in flight (what an admin does meanwhile).
    meanwhile: ClassVar[Callable[[], None] | None] = None

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
        sts = super().client(service, region_name, config)
        mine = "process" if self.key == "process" else "broker"

        class Sts:
            def assume_role(self, **kw: Any) -> Any:
                if Faulty.fault is not None and Faulty.who == mine:
                    meanwhile, Faulty.meanwhile = Faulty.meanwhile, None
                    if meanwhile is not None:
                        meanwhile()
                    raise Faulty.fault
                return sts.assume_role(**kw)

        return Sts()


#: (case, whose AssumeRole fails, the fault, the code logged)
OURS = [
    ("broker_renewal_refused", "process", sts_error("AccessDenied", 403), "AccessDenied"),
    ("our_key_revoked", "process", sts_error("InvalidClientTokenId", 403), "InvalidClientTokenId"),
    ("our_token_expired", "broker", sts_error("ExpiredToken", 400), "ExpiredToken"),
    ("throttled", "broker", sts_error("Throttling", 400), "Throttling"),
    ("sts_unavailable", "broker", sts_error("ServiceUnavailable", 503), "ServiceUnavailable"),
    (
        "unreachable",
        "broker",
        EndpointConnectionError(endpoint_url="https://sts.us-east-1.amazonaws.com"),
        "EndpointConnectionError",
    ),
]


class Mailer:
    def __init__(self) -> None:
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        self.sent.append(email)


@pytest.fixture
def mailer():  # type: ignore[no-untyped-def]
    m = Mailer()
    set_mailer(m)
    yield m
    set_mailer(None)


@pytest.fixture
def alerts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The jobs queued by validation (the connection alert among them), not run."""
    from cloudoptics.notifications import jobs as notification_jobs

    queued: list[tuple[str, dict[str, Any]]] = []

    async def record(app: Any, name: str, lock: str, **kwargs: Any) -> None:
        queued.append((name, kwargs))

    monkeypatch.setattr(notification_jobs, "defer_once", record)
    monkeypatch.setattr("cloudoptics.platform.jobs.get_job_app", lambda: None)
    return queued


@pytest.fixture(autouse=True)
def _own_session_factory():  # type: ignore[no-untyped-def]
    """Each test swaps the AWS session factory; none is left for the next test file."""
    yield
    service.set_session_factory(None)


@pytest.fixture
def broker():  # type: ignore[no-untyped-def]
    """Swaps in the real ``SessionFactory`` over ``Faulty`` STS (call it to swap)."""

    def use(who: str, fault: BaseException | None) -> None:
        Faulty.who, Faulty.fault = who, fault
        service.set_session_factory(
            SessionFactory(broker_role_arn=BROKER, make_session=Faulty, clock=lambda: NOW)
        )

    yield use
    Faulty.who, Faulty.fault, Faulty.meanwhile = "broker", None, None
    service.set_session_factory(None)


async def healthy_connection(
    client: AsyncClient, login, email: str
) -> tuple[str, str, dict[str, str]]:  # type: ignore[no-untyped-def]
    """A connection validated healthy (with the usual fake AWS), as an admin left it."""
    account = "".join(secrets.choice("0123456789") for _ in range(12))
    service.set_session_factory(FakeSessionFactory(healthy_clients(account)))
    headers = await login(email)
    tenant = (
        await client.post("/v1/tenants", json={"name": "W", "countryCode": "KE"}, headers=headers)
    ).json()["id"]
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    connection = r.json()["connection"]["id"]
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
    )
    assert r.status_code == 200 and r.json()["status"] == "healthy", r.text
    return tenant, connection, headers


def history(owner_sql, tenant: str, connection: str) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    """What a check leaves behind besides the row: its run, audit rows, notifications."""
    return (
        owner_sql(
            "SELECT count(*) FROM sync_run WHERE connection_id = %s "
            "AND job_type = 'connection.validate'",
            connection,
        ),
        owner_sql(
            "SELECT action FROM audit_log WHERE tenant_id = %s AND action LIKE 'connection.%%' "
            "ORDER BY id",
            tenant,
        ),
        owner_sql("SELECT kind FROM notification WHERE tenant_id = %s", tenant),
    )


@pytest.mark.parametrize(("case", "who", "fault", "code"), OURS, ids=[c[0] for c in OURS])
async def test_3a_3_a_fault_on_our_side_decides_nothing_and_alerts_no_one(
    client: AsyncClient,
    login,
    owner_sql,
    mailer,
    alerts,
    broker,
    caplog: pytest.LogCaptureFixture,
    case: str,
    who: str,
    fault: BaseException,
    code: str,
) -> None:  # type: ignore[no-untyped-def]
    """The 6-hourly health check of a healthy connection while AWS gives no answer about the
    customer's role: the connection keeps everything it had (status, health, checks, last
    validated, no run, no audit row), no alert is queued and no email sent, one ERROR line
    names AWS's code and the ids (never AWS's message or an ARN), and the job fails so the
    queue retries it."""
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    tenant, connection, _ = await healthy_connection(client, login, f"ours-{case}@example.com")
    before = owner_sql(STATE, connection)
    done = history(owner_sql, tenant, connection)
    broker(who, fault)
    caplog.set_level(logging.ERROR, logger="cloudoptics.connectors.service")
    with pytest.raises(CouldNotCheck) as caught:
        await jobs.check_connection(tenant, connection)
    # The queue logs a failed job with its traceback: AWS's error (its message names an ARN)
    # is not in it.
    assert "arn:" not in "".join(traceback.format_exception(caught.value))
    assert owner_sql(STATE, connection) == before
    assert history(owner_sql, tenant, connection) == done
    assert alerts == [] and mailer.sent == []
    said = [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == "cloudoptics.connectors.service"
    ]
    assert said == [
        (
            logging.ERROR,
            f"connection {connection} of tenant {tenant} not checked: AWS gave no answer "
            f"at assume_role ({code})",
        )
    ]


@pytest.mark.parametrize(("case", "who", "fault", "code"), OURS[:4], ids=[c[0] for c in OURS[:4]])
async def test_3a_3_a_queued_check_that_could_not_be_made_gives_the_status_back(
    client: AsyncClient,
    login,
    owner_sql,
    mailer,
    alerts,
    broker,
    case: str,
    who: str,
    fault: BaseException,
    code: str,
) -> None:  # type: ignore[no-untyped-def]
    """ "Check again" with jobs queued sets the connection to validating; when the job can
    decide nothing, the connection has its own status back (never "Checking…" for good, and
    the 6-hourly check, which skips validating connections, keeps checking it)."""
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    tenant, connection, _ = await healthy_connection(client, login, f"queued-{case}@example.com")
    before = owner_sql(STATE, connection)
    owner_sql("UPDATE cloud_connection SET status = 'validating' WHERE id = %s", connection)
    broker(who, fault)
    with pytest.raises(CouldNotCheck):
        await jobs.validate_connection(tenant, connection)
    assert owner_sql(STATE, connection) == before
    assert alerts == [] and mailer.sent == []


async def test_3a_3_a_queued_check_of_a_new_connection_goes_back_to_pending(
    client: AsyncClient, login, owner_sql, mailer, alerts, broker
) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    account = "".join(secrets.choice("0123456789") for _ in range(12))
    headers = await login("queued-new@example.com")
    tenant = (
        await client.post("/v1/tenants", json={"name": "W", "countryCode": "KE"}, headers=headers)
    ).json()["id"]
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    connection = r.json()["connection"]["id"]
    owner_sql("UPDATE cloud_connection SET status = 'validating' WHERE id = %s", connection)
    broker("process", sts_error("AccessDenied", 403))
    with pytest.raises(CouldNotCheck):
        await jobs.validate_connection(tenant, connection)
    assert owner_sql("SELECT status, health FROM cloud_connection WHERE id = %s", connection) == [
        ("pending", None)
    ]


async def test_3a_3_a_queued_check_that_fails_on_our_side_otherwise_gives_the_status_back(
    client: AsyncClient, login, owner_sql, mailer, alerts, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """KMS failing (or any other fault before a result) leaves nothing stored either: the
    connection has its status back, not validating for good."""
    from cloudoptics.connectors import jobs

    tenant, connection, _ = await healthy_connection(client, login, "queued-kms@example.com")
    before = owner_sql(STATE, connection)
    owner_sql("UPDATE cloud_connection SET status = 'validating' WHERE id = %s", connection)

    def kms_down(*_: Any, **__: Any) -> tuple[str, bytes | None]:
        raise TimeoutError

    monkeypatch.setattr(service, "open_external_id", kms_down)
    with pytest.raises(TimeoutError):
        await jobs.validate_connection(tenant, connection)
    assert owner_sql(STATE, connection) == before
    assert alerts == [] and mailer.sent == []


def waits(task: Any) -> list[float]:
    """The seconds a task's failed job waits before each retry, until it is given up."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    out: list[float] = []
    while True:
        now = datetime.now(UTC)
        decision = task.retry_strategy.get_retry_decision(
            exception=RuntimeError(), job=SimpleNamespace(attempts=len(out))
        )
        if decision is None:
            return out
        out.append(round((decision.retry_at - now).total_seconds()))


def test_3a_3_a_check_that_got_no_answer_is_tried_again_over_minutes() -> None:
    """A queued validation that got no answer is tried again after a wait, not at once
    (Procrastinate's RetryStrategy): its attempts cover several minutes, so a throttled
    minute does not use them all up, and no single wait is long, since a retry waiting in
    todo holds the queueing lock (a "Check again" meanwhile queues nothing). The 6-hourly
    check and the inventory scan wait before their retry too (the #236 review's I1)."""
    from cloudoptics.connectors.jobs import check_connection, validate_connection
    from cloudoptics.inventory.jobs import scan

    validate = waits(validate_connection)
    assert len(validate) >= 3 and min(validate) > 0
    assert sum(validate) >= 180 and max(validate) <= 120
    assert waits(check_connection) and min(waits(check_connection)) >= 60
    assert waits(scan) and min(waits(scan)) >= 60


async def new_connection(client: AsyncClient, login, email: str) -> tuple[str, str]:  # type: ignore[no-untyped-def]
    """A connection made by an admin, not yet checked (pending, no health)."""
    account = "".join(secrets.choice("0123456789") for _ in range(12))
    headers = await login(email)
    tenant = (
        await client.post("/v1/tenants", json={"name": "W", "countryCode": "KE"}, headers=headers)
    ).json()["id"]
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    return tenant, r.json()["connection"]["id"]


async def test_3a_3_a_new_connection_whose_checks_got_no_answer_is_checked_again(
    client: AsyncClient, login, owner_sql, mailer, alerts, broker, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """A connection whose stack has reported (its callback arrived: the version it reported,
    or a stack change waiting for its check) but whose every check got no answer is pending
    with no health, which the onboarding and invite pages show as still running. Once it has
    waited 30 minutes, the 6-hourly run queues its validation again (with the follow-ups a
    first check starts). A connection whose stack never reported is left alone, and so is
    one made in the last 30 minutes (the #236 review's I1)."""
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    stranded = await new_connection(client, login, "stranded@example.com")
    stack_change = await new_connection(client, login, "stranded-change@example.com")
    never_deployed = await new_connection(client, login, "never-deployed@example.com")
    recent = await new_connection(client, login, "stranded-recent@example.com")
    for _, c in (stranded, recent):
        owner_sql("UPDATE cloud_connection SET stack_version = '2.4.0' WHERE id = %s", c)
    owner_sql(
        "UPDATE cloud_connection SET pending_stack = CAST(%s AS jsonb) WHERE id = %s",
        '{"stackName": "cloudoptics-access", "stackVersion": "2.4.0"}',
        stack_change[1],
    )
    tenant, connection = stranded
    owner_sql("UPDATE cloud_connection SET status = 'validating' WHERE id = %s", connection)
    broker("broker", sts_error("Throttling", 400))
    for _ in range(1 + len(waits(jobs.validate_connection))):  # every attempt the queue makes
        with pytest.raises(CouldNotCheck):
            await jobs.validate_connection(tenant, connection)
    assert owner_sql("SELECT status, health FROM cloud_connection WHERE id = %s", connection) == [
        ("pending", None)
    ]
    for _, c in (stranded, stack_change, never_deployed):
        owner_sql(
            "UPDATE cloud_connection SET created_at = now() - interval '31 minutes' WHERE id = %s",
            c,
        )

    queued: list[tuple[str, str, str]] = []

    async def capture(app: Any, name: str, lock: str, *_: Any, **kw: Any) -> None:
        queued.append((name, lock, kw["connection_id"]))

    monkeypatch.setattr(jobs, "defer_once", capture)
    await jobs.health_check(0)
    ours = {c for _, c in (stranded, stack_change, never_deployed, recent)}
    assert sorted(q for q in queued if q[2] in ours) == sorted(
        (jobs.VALIDATE_TASK, f"validate:{c}", c) for c in (stranded[1], stack_change[1])
    )


async def test_3a_3_a_reconnected_connection_is_checked_again_only_once_its_new_stack_reports(
    client: AsyncClient, login, owner_sql, mailer, alerts, broker, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Reconnect gives a disconnected account a new External ID and sends it back to pending.
    The old stack's reported version is not a report from the new stack: until the customer
    deploys it, the old role refuses the new External ID, and a check would mark the
    connection failed. So the 6-hourly run leaves it alone. Once the new stack reports (its
    callback), a check that got no answer is picked up like any other (the #236 verify's R1).
    """
    from cloudoptics.connectors import jobs

    tenant, connection, headers = await healthy_connection(client, login, "reconnected@example.com")
    owner_sql(
        "UPDATE cloud_connection SET stack_name = 'cloudoptics-access', stack_version = '2.4.0' "
        "WHERE id = %s",
        connection,
    )
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    base = f"/v1/tenants/{tenant}/connections"
    assert (await client.delete(f"{base}/{connection}", headers=headers)).status_code == 204
    r = await client.post(base, json={"awsAccountId": acct.strip()}, headers=headers)
    assert r.status_code == 201 and r.json()["connection"]["id"] == connection, r.text
    setup = r.json()
    # The setup offered is the older stack's (the version is not what decides it).
    assert setup["connection"]["stackVersion"] is None
    assert setup["updateAvailable"] is True and setup["updateOptional"] is False
    owner_sql(
        "UPDATE cloud_connection SET created_at = now() - interval '31 minutes' WHERE id = %s",
        connection,
    )
    queued: list[tuple[str, str, str]] = []

    async def capture(app: Any, name: str, lock: str, *_: Any, **kw: Any) -> None:
        queued.append((name, lock, kw["connection_id"]))

    monkeypatch.setattr(jobs, "defer_once", capture)
    await jobs.health_check(0)
    assert [q for q in queued if q[2] == connection] == []

    # The customer deploys the stack with the new External ID; its first check gets no answer.
    broker("broker", sts_error("Throttling", 400))
    r = await client.post(
        "/v1/cfn/callback",
        json={
            "requestType": "Create",
            "ref": setup["connectionRef"],
            "tenantId": tenant,
            "externalId": setup["externalId"],
            "accountId": acct.strip(),
            "management": True,
            "stackName": "cloudoptics-access",
            "templateVersion": "2.4.0",
        },
    )
    assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
    assert owner_sql("SELECT status, health FROM cloud_connection WHERE id = %s", connection) == [
        ("pending", None)
    ]
    await jobs.health_check(0)
    assert [q for q in queued if q[2] == connection] == [
        (jobs.VALIDATE_TASK, f"validate:{connection}", connection)
    ]
    assert alerts == [] and mailer.sent == []


async def test_3a_3_a_disconnect_during_a_check_that_got_no_answer_stays(
    client: AsyncClient, login, owner_sql, mailer, alerts, broker
) -> None:  # type: ignore[no-untyped-def]
    """An admin disconnects while a queued check waits on AWS, which then gives no answer.
    The status given back is the check's own "validating" only: the disconnect stands, and is
    not undone to the pending a never-checked connection would get (the #236 verify's N-a)."""
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    tenant, connection, headers = await healthy_connection(client, login, "gone@example.com")
    owner_sql("UPDATE cloud_connection SET status = 'validating' WHERE id = %s", connection)
    loop = asyncio.get_running_loop()
    answers: list[int] = []

    def disconnect() -> None:  # in the thread waiting on STS; the route runs on the loop
        url = f"/v1/tenants/{tenant}/connections/{connection}"
        pending = asyncio.run_coroutine_threadsafe(client.delete(url, headers=headers), loop)
        answers.append(pending.result(timeout=30).status_code)

    broker("broker", sts_error("Throttling", 400))
    Faulty.meanwhile = disconnect
    with pytest.raises(CouldNotCheck):
        await jobs.validate_connection(tenant, connection)
    assert answers == [204]
    assert owner_sql("SELECT status, health FROM cloud_connection WHERE id = %s", connection) == [
        ("disconnected", None)
    ]
    assert alerts == [] and mailer.sent == []


async def queued_check(
    client: AsyncClient, owner_sql, path: str, headers: dict[str, str]
) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """ "Check again" with jobs queued, as on staging and production: the job's arguments."""
    from test_callback_lifecycle import QueueMode, jobs_for

    from cloudoptics.connectors import jobs

    with QueueMode():
        r = await client.post(f"{path}/validate", headers=headers)
    assert r.status_code == 202, r.text
    [(task, args, _)] = jobs_for(owner_sql, path.rsplit("/", 1)[1])
    assert task == jobs.VALIDATE_TASK
    return dict(args)


async def reconnect(
    client: AsyncClient, base: str, connection: str, acct: str, headers: dict[str, str]
) -> dict[str, Any]:
    """An admin disconnects the account and connects it again: a new External ID."""
    assert (await client.delete(f"{base}/{connection}", headers=headers)).status_code == 204
    r = await client.post(base, json={"awsAccountId": acct.strip()}, headers=headers)
    assert r.status_code == 201 and r.json()["connection"]["id"] == connection, r.text
    return dict(r.json())


@pytest.fixture
def queued_alerts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The connection alerts validation queues, not run (``alerts`` without stubbing the job
    app, which the queued checks here need)."""
    from cloudoptics.notifications import jobs as notification_jobs

    queued: list[str] = []

    async def record(app: Any, name: str, lock: str, **kwargs: Any) -> None:
        queued.append(name)

    monkeypatch.setattr(notification_jobs, "defer_once", record)
    return queued


async def test_3a_3_a_check_queued_before_a_reconnect_leaves_the_new_connection_alone(
    client: AsyncClient, login, owner_sql, mailer, queued_alerts, broker
) -> None:  # type: ignore[no-untyped-def]
    """A validation retry waits in todo (its first attempt got no answer) while an admin
    disconnects and reconnects the account. It then runs before the new stack reports: the
    old role refuses the new External ID, which says nothing about the new stack, and before
    3a-HOLD-3b the connection was marked failed. The job carries a tag of the External ID it
    was queued for (never the ID: job arguments are stored and logged), so it does nothing:
    the reconnected connection stays pending, with no run, audit row or alert (the #236
    verify's N-e). Nor does it queue a check for the new External ID: the new stack has not
    reported, so its role is not there yet."""
    from test_callback_lifecycle import jobs_for

    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    tenant, connection, headers = await healthy_connection(client, login, "n-e@example.com")
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    base = f"/v1/tenants/{tenant}/connections"
    try:
        args = await queued_check(client, owner_sql, f"{base}/{connection}", headers)
        broker("broker", sts_error("Throttling", 400))
        with pytest.raises(CouldNotCheck):
            await jobs.validate_connection(**args)
        setup = await reconnect(client, base, connection, acct, headers)
        assert setup["externalId"] not in str(args)
        before = owner_sql(STATE, connection)
        done = history(owner_sql, tenant, connection)
        broker("broker", sts_error("AccessDenied", 403))  # the old role, the new External ID
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)
        assert await jobs.validate_connection(**args) == "skipped"
        assert jobs_for(owner_sql, connection) == []
        assert owner_sql(STATE, connection) == before
        assert before[0][:2] == ("pending", None)
        assert history(owner_sql, tenant, connection) == done
        assert queued_alerts == [] and mailer.sent == []
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


async def test_3a_3_a_check_asked_for_while_an_old_retry_waits_still_runs(
    client: AsyncClient, login, owner_sql, mailer, broker
) -> None:  # type: ignore[no-untyped-def]
    """While the old retry waits in todo it holds the queueing lock ``validate:<id>``, so the
    new stack's callback after the reconnect queues nothing ("a single job in todo status";
    a second defer raises AlreadyEnqueued, Procrastinate's queueing locks) but sets the
    connection validating. The old job, finding a new External ID and a connection waiting
    for a check, queues that check for the new one, after the new role's delay. Without it
    the connection would stay validating until the 6-hourly run takes it up (``OWED``). The
    new job's tag matches, so it validates as usual."""
    from test_callback_lifecycle import QueueMode, jobs_for

    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.access import NEW_ROLE_DELAY_SECONDS
    from cloudoptics.connectors.validation import CouldNotCheck

    tenant, connection, headers = await healthy_connection(client, login, "n-e-again@example.com")
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    acct = acct.strip()
    base = f"/v1/tenants/{tenant}/connections"
    try:
        args = await queued_check(client, owner_sql, f"{base}/{connection}", headers)
        broker("broker", sts_error("Throttling", 400))
        with pytest.raises(CouldNotCheck):
            await jobs.validate_connection(**args)
        setup = await reconnect(client, base, connection, acct, headers)
        service.set_session_factory(FakeSessionFactory(healthy_clients(acct)))  # the new stack
        body = {
            "requestType": "Create",
            "ref": setup["connectionRef"],
            "tenantId": tenant,
            "externalId": setup["externalId"],
            "accountId": acct,
            "management": True,
            "stackName": "cloudoptics-access",
            "templateVersion": "2.4.0",
        }
        with QueueMode():
            r = await client.post("/v1/cfn/callback", json=body)
        assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
        assert owner_sql("SELECT status FROM cloud_connection WHERE id = %s", connection) == [
            ("validating",)
        ]
        assert [a for _, a, _ in jobs_for(owner_sql, connection)] == [args]  # folded into it

        # The worker runs the old retry: while it runs it is "doing", which frees its lock.
        owner_sql(
            "UPDATE procrastinate_jobs SET status = 'doing' WHERE args->>'connection_id' = %s",
            connection,
        )
        with QueueMode():
            assert await jobs.validate_connection(**args) == "skipped"
        [(task, new, _)] = jobs_for(owner_sql, connection)
        assert task == jobs.VALIDATE_TASK and new["tag"] not in (None, args["tag"])
        assert setup["externalId"] not in str(new)
        [(wait,)] = owner_sql(
            "SELECT round(extract(epoch FROM scheduled_at - now())) FROM procrastinate_jobs "
            "WHERE status = 'todo' AND args->>'connection_id' = %s",
            connection,
        )
        assert NEW_ROLE_DELAY_SECONDS - 10 <= wait <= NEW_ROLE_DELAY_SECONDS
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)
        with QueueMode():
            assert await jobs.validate_connection(**new) == "healthy"
        assert owner_sql(
            "SELECT status, stack_name, stack_version FROM cloud_connection WHERE id = %s",
            connection,
        ) == [("healthy", "cloudoptics-access", "2.4.0")]
        assert mailer.sent == []
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


async def test_3a_3_a_health_check_queued_before_a_reconnect_leaves_the_new_connection_alone(
    client: AsyncClient, login, owner_sql, mailer, alerts, broker, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """The 6-hourly run's jobs carry the tag too: its check, whose one retry waits 120 s,
    and the validation of a connection left without an answer (``STRANDED``). A check queued
    before a reconnect does nothing to the reconnected connection."""
    from cloudoptics.connectors import jobs

    tenant, connection, headers = await healthy_connection(client, login, "n-e-6h@example.com")
    stranded_tenant, stranded = await new_connection(client, login, "n-e-stranded@example.com")
    owner_sql(
        "UPDATE cloud_connection SET stack_version = '2.4.0', "
        "created_at = now() - interval '31 minutes' WHERE id = %s",
        stranded,
    )
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    queued: dict[str, tuple[str, dict[str, Any]]] = {}

    async def capture(app: Any, name: str, lock: str, *_: Any, **kw: Any) -> None:
        queued[kw["connection_id"]] = (name, kw)

    monkeypatch.setattr(jobs, "defer_once", capture)
    await jobs.health_check(0)
    name, args = queued[connection]
    assert name == jobs.CHECK_TASK
    for c in (connection, stranded):
        kw = queued[c][1]
        [(enc,)] = owner_sql("SELECT external_id_enc FROM cloud_connection WHERE id = %s", c)
        assert kw["tag"] == jobs.stored_tag("aws", enc) and len(kw["tag"]) == 16
    assert queued[stranded][0] == jobs.VALIDATE_TASK and stranded_tenant
    # The other clouds' checks carry no tag: DigitalOcean's column holds its API token, which
    # every token refresh rewrites, so a tag would make its checks skip themselves.
    assert jobs.stored_tag("digitalocean", enc) is None and jobs.tag_arg(None) == {}

    await reconnect(client, f"/v1/tenants/{tenant}/connections", connection, acct, headers)
    before = owner_sql(STATE, connection)
    done = history(owner_sql, tenant, connection)
    broker("broker", sts_error("AccessDenied", 403))
    assert await jobs.check_connection(**args) == "skipped"
    assert owner_sql(STATE, connection) == before
    assert history(owner_sql, tenant, connection) == done
    assert alerts == [] and mailer.sent == []


#: (check, service, call): every check validation makes once the role is assumed.
LATER = [
    ("cost_explorer", "ce", "get_cost_and_usage"),
    ("cur_export", "bcm-data-exports", "list_exports"),
    ("cur_delivery", "s3", "list_objects_v2"),
    ("organization", "organizations", "describe_organization"),
    ("savings_plans", "savingsplans", "describe_savings_plans"),
]


#: (case, the fault, the code logged): AWS not answering at a check made with the role.
NOT_NOW = [
    ("server_error", lambda: sts_error("ServiceUnavailable", 503), "ServiceUnavailable"),
    (
        "read_timeout",
        lambda: ReadTimeoutError(endpoint_url="https://ce.us-east-1.amazonaws.com"),
        "ReadTimeoutError",
    ),
]


@pytest.mark.parametrize(("check", "aws_service", "call"), LATER, ids=[c[0] for c in LATER])
@pytest.mark.parametrize(("case", "fault", "code"), NOT_NOW, ids=[c[0] for c in NOT_NOW])
async def test_3a_3_no_answer_at_a_later_check_decides_nothing_either(
    client: AsyncClient,
    login,
    owner_sql,
    mailer,
    alerts,
    caplog: pytest.LogCaptureFixture,
    check: str,
    aws_service: str,
    call: str,
    case: str,
    fault: Any,
    code: str,
) -> None:  # type: ignore[no-untyped-def]
    """The role assumed, then AWS answers "not now" at one of the checks, or never answers
    (botocore's own error, the #236 review's M1): that is no answer about the role's
    permissions either, so the connection stays healthy (never degraded on a server error)
    and no one is told."""
    from fake_aws import FakeClient

    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.validation import CouldNotCheck

    tenant, connection, _ = await healthy_connection(
        client, login, f"later-{check}-{case}@example.com"
    )
    before = owner_sql(STATE, connection)
    done = history(owner_sql, tenant, connection)
    factory = service.get_session_factory()
    factory.clients[aws_service] = FakeClient(**{call: fault()})
    caplog.set_level(logging.ERROR, logger="cloudoptics.connectors.service")
    with pytest.raises(CouldNotCheck):
        await jobs.check_connection(tenant, connection)
    assert owner_sql(STATE, connection) == before
    assert history(owner_sql, tenant, connection) == done
    assert alerts == [] and mailer.sent == []
    assert [
        r.getMessage() for r in caplog.records if r.name == "cloudoptics.connectors.service"
    ] == [
        f"connection {connection} of tenant {tenant} not checked: AWS gave no answer "
        f"at {check} ({code})"
    ]


async def test_3a_3_check_again_says_so_when_a_later_check_gets_no_answer(
    client: AsyncClient, login, owner_sql, mailer, alerts
) -> None:  # type: ignore[no-untyped-def]
    """Cost Explorer unreachable once the role is assumed: "Check again" answers the 503
    problem, never a 500, and the connection is as it was (the #236 review's M1)."""
    from fake_aws import FakeClient

    tenant, connection, headers = await healthy_connection(client, login, "again-ce@example.com")
    before = owner_sql(STATE, connection)
    factory = service.get_session_factory()
    factory.clients["ce"] = FakeClient(
        get_cost_and_usage=EndpointConnectionError(
            endpoint_url="https://ce.us-east-1.amazonaws.com"
        )
    )
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
    )
    assert r.status_code == 503, r.text
    assert r.json()["code"] == "check_unavailable"
    assert owner_sql(STATE, connection) == before
    assert alerts == [] and mailer.sent == []


async def test_3a_3_codes_about_the_callers_account_at_a_later_check_are_the_customers(
    client: AsyncClient, login, owner_sql, mailer, alerts
) -> None:  # type: ignore[no-untyped-def]
    """Once the role is assumed, every call is made as the customer's role in their account:
    a code that before the AssumeRole is about our own credentials (here OptInRequired) is
    then about theirs, an answer. Degraded, and the admins are told (the #236 review's
    N1)."""
    from fake_aws import FakeClient, client_error

    from cloudoptics.connectors import jobs

    tenant, connection, _ = await healthy_connection(client, login, "later-optin@example.com")
    factory = service.get_session_factory()
    factory.clients["ce"] = FakeClient(get_cost_and_usage=client_error("OptInRequired"))
    assert await jobs.check_connection(tenant, connection) == "degraded"
    [(status, health, _, error, *_)] = owner_sql(STATE, connection)
    assert (status, health, error) == (
        "degraded",
        "degraded",
        {"code": "check_failed", "check": "cost_explorer"},
    )
    assert [name for name, _ in alerts] == ["notifications:connection.alert"]


async def test_3a_3_a_denied_later_check_still_degrades_and_alerts(
    client: AsyncClient, login, owner_sql, mailer, alerts
) -> None:  # type: ignore[no-untyped-def]
    """A denial at a later check is an answer about the role's permissions: degraded, and the
    admins are told, as before."""
    from fake_aws import FakeClient, client_error

    from cloudoptics.connectors import jobs

    tenant, connection, _ = await healthy_connection(client, login, "later-denied@example.com")
    factory = service.get_session_factory()
    factory.clients["savingsplans"] = FakeClient(
        describe_savings_plans=client_error("AccessDeniedException")
    )
    assert await jobs.check_connection(tenant, connection) == "degraded"
    [(status, health, _, error, *_)] = owner_sql(STATE, connection)
    assert (status, health, error) == (
        "degraded",
        "degraded",
        {"code": "check_failed", "check": "savings_plans"},
    )
    assert [name for name, _ in alerts] == ["notifications:connection.alert"]


async def test_3a_3_the_customers_role_refusing_us_still_fails_and_alerts(
    client: AsyncClient, login, owner_sql, mailer, alerts, broker
) -> None:  # type: ignore[no-untyped-def]
    """A plain AccessDenied from the customer's role (its trust policy no longer trusts us with
    this External ID) is an answer about the role: failed, and its admins are told, as
    before."""
    from cloudoptics.connectors import jobs

    tenant, connection, _ = await healthy_connection(client, login, "theirs@example.com")
    broker("broker", sts_error("AccessDenied", 403))
    assert await jobs.check_connection(tenant, connection) == "failed"
    [(status, health, checks, error, *_)] = owner_sql(STATE, connection)
    assert (status, health) == ("failed", "failed")
    assert error == {"code": "AccessDenied", "check": "assume_role"}
    assert [c["status"] for c in checks if c["id"] == "assume_role"] == ["error"]
    assert [name for name, _ in alerts] == ["notifications:connection.alert"]


@pytest.mark.parametrize(("case", "who", "fault", "code"), OURS[::2], ids=[c[0] for c in OURS[::2]])
async def test_3a_3_check_again_says_it_could_not_check_just_now(
    client: AsyncClient,
    login,
    owner_sql,
    mailer,
    alerts,
    broker,
    case: str,
    who: str,
    fault: BaseException,
    code: str,
) -> None:  # type: ignore[no-untyped-def]
    """An admin's "Check again" answered inline: the problem shape (503, a code, a title and
    Retry-After, as the busy answer), and the connection as it was."""
    tenant, connection, headers = await healthy_connection(
        client, login, f"again-{case}@example.com"
    )
    before = owner_sql(STATE, connection)
    broker(who, fault)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
    )
    assert r.status_code == 503, r.text
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.headers["retry-after"] == "60"
    body = r.json()
    assert body["code"] == "check_unavailable"
    assert body["title"] == (
        "We couldn't check this connection just now. Nothing about it has changed; "
        "try again in a few minutes."
    )
    assert "arn:" not in r.text and code not in r.text
    assert owner_sql(STATE, connection) == before
    assert alerts == [] and mailer.sent == []


async def test_3a_3_the_health_check_queues_one_check_per_connection(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    """A check that keeps failing on our side is retried within its job's bounds; the
    6-hourly run queues no second one beside it (its queueing lock, ``check:<id>``, allows one
    job in todo: Procrastinate's queueing locks)."""
    from test_callback_lifecycle import QueueMode

    from cloudoptics.connectors.jobs import CHECK_TASK
    from cloudoptics.platform.jobs import defer_once, get_job_app

    tenant, connection, _ = await healthy_connection(client, login, "flood@example.com")
    try:
        with QueueMode():
            for _ in range(3):  # three 6-hourly runs while the first check waits its turn
                await defer_once(
                    get_job_app(),
                    CHECK_TASK,
                    f"check:{connection}",
                    tenant_id=tenant,
                    connection_id=connection,
                )
        assert owner_sql(
            "SELECT task_name, status FROM procrastinate_jobs WHERE args->>'connection_id' = %s",
            connection,
        ) == [(CHECK_TASK, "todo")]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


WEB_FIXTURES = Path(__file__).resolve().parents[3] / "apps" / "web" / "src" / "api" / "__fixtures__"


async def test_3a_3_the_web_says_check_unavailable_in_the_apis_words(
    client: AsyncClient, login, broker
) -> None:  # type: ignore[no-untyped-def]
    """The capture ``apps/web/src/api/__fixtures__/connection.check_unavailable.json`` is the
    503 "Check again" answers when the check could not run (``instance`` left out: it names
    the request). The web shows its title, from one place (``apps/web/src/lib/checkAgain.ts``,
    whose test compares it with the capture), both for this answer and for a queued check
    that stored nothing (3a-HOLD-3b). The live answer must equal the capture: a changed title
    fails here until the capture and the web's words are changed with it."""
    _, who, fault, _ = OURS[0]
    tenant, connection, headers = await healthy_connection(client, login, "capture@example.com")
    broker(who, fault)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
    )
    assert r.status_code == 503, r.text
    body = {k: v for k, v in r.json().items() if k != "instance"}
    capture = WEB_FIXTURES / "connection.check_unavailable.json"
    assert json.loads(capture.read_text(encoding="utf-8")) == body


async def test_3a_3_check_again_pressed_three_times_queues_one_tagged_check(
    client: AsyncClient, login, owner_sql
) -> None:  # type: ignore[no-untyped-def]
    """Three presses of "Check again" with queued jobs leave one validation job waiting (its
    queueing lock, ``validate:<id>``), and it carries the tag of the External ID the check is
    for, never the ID (3a-HOLD-3b)."""
    from test_callback_lifecycle import QueueMode

    from cloudoptics.connectors import jobs

    tenant, connection, headers = await healthy_connection(client, login, "presses@example.com")
    [(enc,)] = owner_sql("SELECT external_id_enc FROM cloud_connection WHERE id = %s", connection)
    try:
        with QueueMode():
            for _ in range(3):
                r = await client.post(
                    f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
                )
                assert r.status_code == 202, r.text
        rows = owner_sql(
            "SELECT task_name, status, args FROM procrastinate_jobs"
            " WHERE args->>'connection_id' = %s",
            connection,
        )
        assert [(task, state) for task, state, _ in rows] == [(jobs.VALIDATE_TASK, "todo")]
        assert rows[0][2]["tag"] == jobs.stored_tag("aws", enc)
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


async def test_3a_3_a_check_left_validating_with_no_job_is_taken_up(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """A check someone asked for leaves the connection validating until a job decides it. When
    no job will (its last attempt stopped at the job deadline, a cancellation that gives
    nothing back; stall recovery failing it; a worker still on the previous release failing
    it before its body), the 6-hourly run queues it again, with its tag, under
    ``validate:<id>`` (``OWED``). Never beside one that waits or runs: a running check is
    inside its deadline and gives the status back itself. Every cloud: a DigitalOcean
    connection left validating is queued too, with no tag."""
    from test_callback_lifecycle import QueueMode

    from cloudoptics.connectors import jobs

    tenant, connection, headers = await healthy_connection(client, login, "owed@example.com")
    [(enc,)] = owner_sql("SELECT external_id_enc FROM cloud_connection WHERE id = %s", connection)
    other_cloud = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO cloud_connection (id, tenant_id, provider, provider_account_id, "
        "account_type, role_arn, external_id_enc, stack_name, status) VALUES "
        "(%s, %s, 'digitalocean', %s, 'standalone', '-', '\\x02', '-', 'validating')",
        other_cloud,
        tenant,
        str(uuid.uuid4()),
    )
    queued: dict[str, tuple[str, str, dict[str, Any]]] = {}

    async def capture(app: Any, name: str, lock: str, *_: Any, **kw: Any) -> None:
        queued[kw["connection_id"]] = (name, lock, kw)

    try:
        with QueueMode():
            r = await client.post(
                f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
            )
        assert r.status_code == 202, r.text
        monkeypatch.setattr(jobs, "defer_once", capture)
        for state in ("todo", "doing"):
            owner_sql(
                "UPDATE procrastinate_jobs SET status = %s WHERE args->>'connection_id' = %s",
                state,
                connection,
            )
            await jobs.health_check(0)
            assert connection not in queued, state
        owner_sql(
            "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'connection_id' = %s",
            connection,
        )
        await jobs.health_check(0)
        name, lock, kw = queued[connection]
        assert (name, lock) == (jobs.VALIDATE_TASK, f"validate:{connection}")
        assert kw["tag"] == jobs.stored_tag("aws", enc)
        name, lock, kw = queued[other_cloud]
        assert (name, lock) == (jobs.VALIDATE_TASK, f"validate:{other_cloud}")
        assert "tag" not in kw
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)
        owner_sql("DELETE FROM cloud_connection WHERE id = %s", other_cloud)


async def test_3a_3_a_check_stopped_at_its_deadline_is_finished_by_the_6_hourly_run(
    client: AsyncClient, login, owner_sql, mailer, broker, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """End to end, through the worker's own deadline (``deadline_middleware``, cut to 1 s
    while AWS takes 3 s): the check is stopped and the connection left validating; with no
    job left, the 6-hourly run queues it again, and that check ends healthy."""
    from test_callback_lifecycle import QueueMode, jobs_for

    from cloudoptics.connectors import jobs
    from cloudoptics.platform import jobs as platform_jobs

    tenant, connection, headers = await healthy_connection(client, login, "owed-e2e@example.com")
    [(acct,)] = owner_sql(
        "SELECT provider_account_id FROM cloud_connection WHERE id = %s", connection
    )
    try:
        with QueueMode():
            r = await client.post(
                f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
            )
        assert r.status_code == 202, r.text
        [(task, args, _)] = jobs_for(owner_sql, connection)
        broker("broker", sts_error("Throttling", 400))
        Faulty.meanwhile = lambda: time.sleep(3)
        monkeypatch.setitem(platform_jobs.TASK_TIMEOUTS, task, 1)

        async def run() -> Any:
            return await jobs.validate_connection(**dict(args))

        with pytest.raises(TimeoutError):
            await platform_jobs.deadline_middleware(
                run, SimpleNamespace(job=SimpleNamespace(task_name=task, id=None)), None
            )
        await asyncio.sleep(3.5)  # the AssumeRole's thread ends
        assert owner_sql("SELECT status FROM cloud_connection WHERE id = %s", connection) == [
            ("validating",)
        ]
        # That was its last attempt: the job is closed.
        owner_sql(
            "UPDATE procrastinate_jobs SET status = 'failed' WHERE args->>'connection_id' = %s",
            connection,
        )
        queued: dict[str, dict[str, Any]] = {}

        async def capture(app: Any, name: str, lock: str, *_: Any, **kw: Any) -> None:
            queued[kw["connection_id"]] = kw

        monkeypatch.setattr(jobs, "defer_once", capture)
        await jobs.health_check(0)
        service.set_session_factory(FakeSessionFactory(healthy_clients(acct.strip())))
        with QueueMode():
            assert await jobs.validate_connection(**queued[connection]) == "healthy"
        assert owner_sql("SELECT status FROM cloud_connection WHERE id = %s", connection) == [
            ("healthy",)
        ]
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


async def test_3a_3_a_check_that_ran_across_a_reconnect_stores_nothing(
    client: AsyncClient, login, owner_sql, mailer, queued_alerts
) -> None:  # type: ignore[no-untyped-def]
    """A check already past its tag check while an admin disconnects and reconnects the
    account answers for the old External ID. Its result is stored only while the row still
    holds the ciphertext the check used (``service._store_result``), so the reconnected
    connection is left as the reconnect made it."""
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.crypto import get_encryptor

    tenant, connection, _ = await healthy_connection(client, login, "n-e-midway@example.com")
    [(acct, before)] = owner_sql(
        "SELECT provider_account_id, last_validated_at FROM cloud_connection WHERE id = %s",
        connection,
    )
    new = get_encryptor().encrypt(secrets.token_hex(16), uuid.UUID(tenant))

    class Reconnected(FakeSessionFactory):
        """AWS answers, but while the check waits for it the account is reconnected."""

        reconnected = False

        def assume(self, *a: Any, **kw: Any) -> Any:
            if not self.reconnected:
                self.reconnected = True
                owner_sql(
                    "UPDATE cloud_connection SET external_id_enc = %s, status = 'pending', "
                    "health = NULL WHERE id = %s",
                    new,
                    connection,
                )
            return super().assume(*a, **kw)

    service.set_session_factory(Reconnected(healthy_clients(acct.strip())))
    await jobs.validate_connection(tenant, connection)
    assert owner_sql(
        "SELECT status, health, last_validated_at FROM cloud_connection WHERE id = %s",
        connection,
    ) == [("pending", None, before)]
    assert queued_alerts == [] and mailer.sent == []


@pytest.mark.parametrize("proven", [True, False], ids=["stack-proven", "stack-refused"])
async def test_3a_3_a_check_of_a_reported_stack_that_ran_across_a_reconnect_changes_nothing(
    client: AsyncClient, login, owner_sql, mailer, queued_alerts, proven: bool
) -> None:  # type: ignore[no-untyped-def]
    """A check of the values a stack reported (``pending_stack``) that ran while an admin
    disconnected and reconnected the account leaves the reconnected connection as the
    reconnect made it, whether the stack's role worked or not: no stack values, no audit
    row, no result, no alert. The stack's values, like the result, are written only while
    the row still holds the ciphertext the check used."""
    from test_callback_lifecycle import PickyFactory

    from cloudoptics.connectors import aws, jobs
    from cloudoptics.connectors.crypto import get_encryptor

    tenant, connection, _ = await healthy_connection(client, login, f"stack-{proven}@example.com")
    [(acct, kind, role, before)] = owner_sql(
        "SELECT provider_account_id, account_type, role_arn, last_validated_at "
        "FROM cloud_connection WHERE id = %s",
        connection,
    )
    acct = acct.strip()
    # A stack with another role than the connection's (the single stack replacing two).
    stack = {
        "accountType": kind,
        "roleArn": aws.billing_role_arn(acct, aws.ACCESS_STACK_NAME),
        "stackName": aws.ACCESS_STACK_NAME,
        "stackVersion": "2.4.0",
        "curBucket": None,
        "curPrefix": None,
    }
    assert stack["roleArn"] != role
    owner_sql(
        "UPDATE cloud_connection SET pending_stack = CAST(%s AS jsonb) WHERE id = %s",
        json.dumps(stack),
        connection,
    )
    new_id = secrets.token_hex(16)
    new = get_encryptor().encrypt(new_id, uuid.UUID(tenant))

    class Reconnected(PickyFactory):
        """While the check waits for AWS, the account is disconnected and connected again
        (the row as the reconnect leaves it). The old role refuses the new External ID."""

        reconnected = False

        def assume(self, role_arn: str, external_id: str, name: str) -> FakeSession:
            if not self.reconnected:
                self.reconnected = True
                owner_sql(
                    "UPDATE cloud_connection SET status = 'pending', health = NULL, "
                    "external_id_enc = %s, stack_name = %s, stack_version = NULL, "
                    "pending_stack = NULL WHERE id = %s",
                    new,
                    aws.STACK_NAME,
                    connection,
                )
            return super().assume(role_arn, external_id, name)

    factory = Reconnected(healthy_clients(acct))
    factory.denied.add(new_id)
    if not proven:
        factory.denied.add(stack["roleArn"])
    service.set_session_factory(factory)
    outcome = await jobs.validate_connection(tenant, connection)
    assert owner_sql(
        "SELECT status, health, stack_name, stack_version, role_arn, pending_stack, "
        "last_validated_at FROM cloud_connection WHERE id = %s",
        connection,
    ) == [("pending", None, aws.STACK_NAME, None, role, None, before)]
    assert owner_sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action IN "
        "('connection.stack_changed', 'connection.stack_change_rejected')",
        tenant,
    ) == [(0,)]
    assert queued_alerts == [] and mailer.sent == []
    assert outcome == "superseded"


async def test_3a_3_a_check_whose_secret_is_rewritten_meanwhile_gives_the_status_back(
    client: AsyncClient, login, owner_sql, mailer, queued_alerts
) -> None:  # type: ignore[no-untyped-def]
    """A queued check during which the same External ID is written again under a new
    ciphertext (the one rewrite under KMS of a secret from before it, ``secrets.reencrypt``)
    stores nothing: it answers for the ciphertext it read. It gives the connection its
    status back, as a check that decided nothing does, so "Check again" says it could not
    check instead of showing "Checking…" until the 6-hourly run."""
    from cloudoptics.connectors import jobs
    from cloudoptics.connectors.crypto import get_encryptor

    tenant, connection, headers = await healthy_connection(client, login, "rewrite@example.com")
    [(acct, before)] = owner_sql(
        "SELECT provider_account_id, last_validated_at FROM cloud_connection WHERE id = %s",
        connection,
    )
    try:
        args = await queued_check(
            client, owner_sql, f"/v1/tenants/{tenant}/connections/{connection}", headers
        )

        class Rewritten(FakeSessionFactory):
            """While the check waits for AWS, its External ID is encrypted again."""

            rewritten = False

            def assume(self, *a: Any, **kw: Any) -> Any:
                if not self.rewritten:
                    self.rewritten = True
                    [(old,)] = owner_sql(
                        "SELECT external_id_enc FROM cloud_connection WHERE id = %s", connection
                    )
                    enc, tid = get_encryptor(), uuid.UUID(tenant)
                    owner_sql(
                        "UPDATE cloud_connection SET external_id_enc = %s WHERE id = %s",
                        enc.encrypt(enc.decrypt(bytes(old), tid), tid),
                        connection,
                    )
                return super().assume(*a, **kw)

        service.set_session_factory(Rewritten(healthy_clients(acct.strip())))
        outcome = await jobs.validate_connection(**args)
        assert owner_sql(
            "SELECT status, health, last_validated_at FROM cloud_connection WHERE id = %s",
            connection,
        ) == [("healthy", "healthy", before)]
        assert queued_alerts == [] and mailer.sent == []
        assert outcome == "superseded"
    finally:
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)


async def test_3a_3_a_check_that_upgrades_its_own_secret_stores_its_result(
    client: AsyncClient, login, owner_sql, mailer, queued_alerts, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """A check that reads a secret from before KMS writes it again under KMS in its own
    transaction (``open_external_id``), and its result is stored against that new
    ciphertext."""
    from test_crypto_kms import KEY_ARN, FakeKms

    from cloudoptics.connectors import crypto, jobs
    from cloudoptics.platform.settings import get_settings

    tenant, connection, headers = await healthy_connection(client, login, "upgrade@example.com")
    [(enc, before)] = owner_sql(
        "SELECT external_id_enc, last_validated_at FROM cloud_connection WHERE id = %s",
        connection,
    )
    assert bytes(enc)[:1] == b"\x01"  # from before KMS
    kms = FakeKms()
    try:
        args = await queued_check(
            client, owner_sql, f"/v1/tenants/{tenant}/connections/{connection}", headers
        )
        monkeypatch.setattr(crypto, "_broker_kms_client", lambda: kms)
        monkeypatch.setattr(crypto, "_waited_kms_client", lambda: kms)
        monkeypatch.setattr(get_settings(), "kms_key_id", KEY_ARN)
        crypto.get_encryptor.cache_clear()
        assert await jobs.validate_connection(**args) == "healthy"
        [(status, after, now)] = owner_sql(
            "SELECT status, last_validated_at, external_id_enc FROM cloud_connection WHERE id = %s",
            connection,
        )
        assert status == "healthy" and after > before and bytes(now)[:1] == b"\x02"
    finally:
        monkeypatch.undo()
        crypto.get_encryptor.cache_clear()
        owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", connection)
