"""Staff are emailed when our own AWS access fails (OURSIDE-ALERT; docs/11g RB-34, ADR-029 §8).

Since 3a-HOLD-3 a fault on our side decides nothing about any customer; this alert is how staff
hear of it. The checks run as on staging: the 6-hourly ``connection.check`` jobs are queued and
run by a Procrastinate worker over the real ``SessionFactory``, whose STS (``Broken``) refuses
what AWS would refuse; ``ourside.run`` is the 15-minute job's body, given the time it runs at.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import httpx
import psycopg
import pytest
import yaml
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
    PartialCredentialsError,
)
from conftest import ADMIN_URL, API_DIR, _with_db
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import AsyncClient
from pydantic import SecretStr
from test_drift_migration import plain_owner
from test_our_side_faults import STATE, healthy_connection, history, sts_error
from test_session_factory import BROKER, NOW, FakeSession
from test_settings_guard import deployed

from cloudoptics.connectors import ourside, service
from cloudoptics.connectors.aws import BrokerRenewalError, RenewalInProgress, SessionFactory
from cloudoptics.connectors.rolesanywhere import RolesAnywhereCredentials, RolesAnywhereError
from cloudoptics.connectors.validation import CouldNotCheck
from cloudoptics.notifications.email import Email, EmailError, set_mailer
from cloudoptics.platform.settings import Settings, get_settings

REPO = Path(__file__).resolve().parents[3]
SPECS = {
    "staging": REPO / "infra" / "digitalocean" / "app.yaml",
    "production": REPO / "infra" / "digitalocean" / "app.production.yaml",
}
STAFF = ("ops-a@cloudoptics.example", "ops-b@cloudoptics.example")
TABLES = ("staff_notification", "ourside_incident", "ourside_signal", "ourside_sweep")
EXPIRED = sts_error("ExpiredToken", 400)
TRUST_ANCHOR = "arn:aws:rolesanywhere:eu-west-2:111111111111:trust-anchor/a"
PROFILE = "arn:aws:rolesanywhere:eu-west-2:111111111111:profile/p"


def unreachable() -> EndpointConnectionError:
    return EndpointConnectionError(endpoint_url="https://sts.eu-west-2.amazonaws.com")


class Broken(FakeSession):
    """STS for the real ``SessionFactory``. ``fault`` fails every call signed with one
    identity's credentials (``who``: "process", our own identity renewing the broker role;
    "broker", the broker's session: the customers' AssumeRole and GetCallerIdentity).
    ``customer`` fails only the AssumeRole of a customer's role: the customer's answer."""

    who: ClassVar[str] = "broker"
    fault: ClassVar[BaseException | None] = None
    customer: ClassVar[BaseException | None] = None
    identities: ClassVar[int] = 0

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
        sts = super().client(service, region_name, config)
        mine = "process" if self.key == "process" else "broker"

        class Sts:
            def assume_role(self, **kw: Any) -> Any:
                if Broken.fault is not None and Broken.who == mine:
                    raise Broken.fault
                if Broken.customer is not None and kw["RoleArn"] != BROKER:
                    raise Broken.customer
                return sts.assume_role(**kw)

            def get_caller_identity(self) -> dict[str, str]:
                Broken.identities += 1
                if Broken.fault is not None and Broken.who == mine:
                    raise Broken.fault
                return {
                    "Account": "111111111111",
                    "Arn": "arn:aws:sts::111111111111:assumed-role/CloudopticsBroker/x",
                    "UserId": "AROAEXAMPLE:x",
                }

        return Sts()


def use_broker(who: str = "broker", fault: BaseException | None = None) -> None:
    """The real ``SessionFactory`` with our broker role, over ``Broken`` STS."""
    Broken.who, Broken.fault = who, fault
    service.set_session_factory(
        SessionFactory(broker_role_arn=BROKER, make_session=Broken, clock=lambda: NOW)
    )


class Outbox:
    """Takes every email; ``refuse`` makes Postmark refuse it (certainly not sent), ``hang``
    makes the send end with no clear answer (it may have gone)."""

    def __init__(self) -> None:
        self.sent: list[Email] = []
        self.tried: list[str] = []
        self.refuse = False
        self.hang = False

    async def send(self, email: Email) -> None:
        self.tried.extend(email.to)
        if self.refuse:
            raise EmailError("postmark_429: 0: too fast", refused=True, code=0)
        if self.hang:
            raise TimeoutError
        self.sent.append(email)


def clear(owner_sql) -> None:  # type: ignore[no-untyped-def]
    for table in TABLES:
        owner_sql(f"DELETE FROM {table}")  # noqa: S608 - constant table names
    owner_sql(
        "DELETE FROM procrastinate_jobs WHERE task_name = ANY(%s) OR queue_name = 'connections'",
        ["connectors:connection.check", "connectors:connection.validate"],
    )


@pytest.fixture
def outbox() -> Iterator[Outbox]:
    box = Outbox()
    set_mailer(box)
    yield box
    set_mailer(None)


@pytest.fixture
def staff(app, owner_sql, monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:  # type: ignore[no-untyped-def]
    """The alert on (as in staging and production), every staff address its recipient,
    nothing left from another test, the AWS session factory put back afterwards, and the
    test's clock (``at``) started at the database's time, which the refusals the checks record
    carry."""
    global START
    START = owner_sql("SELECT now()")[0][0].astimezone(UTC)
    settings = get_settings()
    monkeypatch.setattr(settings, "ourside_alerts", True)
    monkeypatch.setattr(settings, "platform_admin_emails", ", ".join(STAFF))
    monkeypatch.setattr(settings, "roles_anywhere_certificate", "")
    clear(owner_sql)
    yield settings
    clear(owner_sql)
    Broken.who, Broken.fault, Broken.customer = "broker", None, None
    service.set_session_factory(None)


async def run_checks(*pairs: tuple[str, str]) -> None:
    """The 6-hourly checks of these connections, queued (``defer_once``, as ``health_check``
    queues them) and run by a Procrastinate worker until none is left to run now. A check that
    fails is put back for its retry two minutes later, which this run does not wait for. The
    worker's periodic deferrer is left out: the schedule's own jobs (the 6-hourly run over every
    workspace) are not this test's."""
    from procrastinate.worker import Worker

    from cloudoptics.connectors import jobs as connector_jobs
    from cloudoptics.platform import jobs

    async def no_schedule(self: Worker) -> None:
        return None

    app = jobs.get_job_app()
    deferrer = Worker._periodic_deferrer
    Worker._periodic_deferrer = no_schedule  # type: ignore[method-assign]
    try:
        async with app.open_async():
            for tenant, connection in pairs:
                await jobs.defer_once(
                    app,
                    connector_jobs.CHECK_TASK,
                    f"check:{connection}",
                    tenant_id=tenant,
                    connection_id=connection,
                )
            await app.run_worker_async(
                queues=["connections"],
                wait=False,
                install_signal_handlers=False,
                listen_notify=False,
                worker_middleware=[jobs.deadline_middleware],
            )
    finally:
        Worker._periodic_deferrer = deferrer  # type: ignore[method-assign]


def incidents(owner_sql) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT kind, hop, code, workspaces, ended_at IS NOT NULL FROM ourside_incident "
        "ORDER BY opened_at"
    )


def lines(owner_sql) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(  # type: ignore[no-any-return]
        "SELECT split_part(dedupe_key, ':', 3), recipient, status FROM staff_notification "
        "ORDER BY created_at, recipient"
    )


#: The database's time when the test began (set by ``staff``).
START = datetime(2027, 1, 1, tzinfo=UTC)


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def utc(when: datetime) -> str:
    return f"{when.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


# --- the real job path ------------------------------------------------------------------------


async def test_3a_3_ourside_broker_refused_across_two_workspaces_emails_staff_once_per_incident(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings, caplog
) -> None:
    """Our broker's session expired: both workspaces' checks are refused with ExpiredToken.
    One email per staff address once it has lasted 10 minutes, none on the next run; one
    "working again" email each when our credentials work again, with the time they did; a new
    failure is a new incident. No email names a workspace, and no customer gets one."""
    t1, c1, _ = await healthy_connection(client, login, "oa-one@example.com")
    t2, c2, _ = await healthy_connection(client, login, "oa-two@example.com")
    accounts = [
        r[0]
        for r in owner_sql(
            "SELECT provider_account_id FROM cloud_connection WHERE id IN (%s, %s)", c1, c2
        )
    ]
    assert len(accounts) == 2
    use_broker("broker", EXPIRED)
    await run_checks((t1, c1), (t2, c2))
    assert (
        owner_sql(
            "SELECT source, outcome, kind, hop, code, job_id IS NOT NULL FROM ourside_signal "
            "ORDER BY at"
        )
        == [("check", "refused", "broker_credentials", "assume_role", "ExpiredToken", True)] * 2
    )

    # Just begun: not yet 10 minutes, so nothing yet.
    first = await ourside.run(at(1))
    assert (first.status, first.access, first.probe) == ("quiet", "unknown", "refused")
    assert incidents(owner_sql) == [] and outbox.sent == []

    # Still refused 15 minutes on: one incident, one email to each staff address.
    caplog.set_level(logging.INFO)
    opened = await ourside.run(at(16))
    assert (opened.status, opened.access, opened.sent) == ("sent", "failing", 2)
    assert incidents(owner_sql) == [
        ("broker_credentials", "get_caller_identity", "ExpiredToken", 2, False)
    ]
    assert sorted(m.to[0] for m in outbox.sent) == sorted(STAFF)
    email = outbox.sent[0]
    assert email.subject == ourside.FAILING_SUBJECT == "Our own AWS access is failing (RB-34)"
    assert email.tag == "ourside-alert"
    for part in (
        "our broker credentials failed (ExpiredToken at get_caller_identity)",
        "ExpiredToken at assume_role: 2",
        "ExpiredToken at get_caller_identity: 2",
        "Workspaces whose connection check failed on our side since then: 2",
        "Credentials in use: iam-user (access key)",
        "docs/11g RB-34",
    ):
        assert part in email.text, part
    since = owner_sql("SELECT min(at) FROM ourside_signal")[0][0]
    assert f"Since: {utc(since)}" in email.text
    for body in (email.text, email.html):
        for secret in (t1, t2, c1, c2, *accounts, "arn:", "111111111111", "oa-"):
            assert str(secret) not in body
    assert "@" not in caplog.text.replace("@example.com", "")  # no staff address logged

    # The next run: still failing, nothing more.
    again = await ourside.run(at(31))
    assert (again.status, again.access, again.sent) == ("quiet", "failing", 0)
    assert len(outbox.sent) == 2

    # Fixed: the next check of our credentials works; one "working again" email each, with the
    # time it worked (review R-M13).
    use_broker()
    working = await ourside.run(at(46))
    assert (working.status, working.access, working.sent) == ("sent", "working", 2)
    assert incidents(owner_sql)[0][4] is True
    assert [m.subject for m in outbox.sent[2:]] == [ourside.WORKING_SUBJECT] * 2
    assert ourside.WORKING_SUBJECT == "Our own AWS access is working again (RB-34)"
    back = outbox.sent[2].text
    assert f"a check of our credentials worked at {utc(at(46))}." in back
    assert "Workspaces whose connection check failed on our side meanwhile: 2" in back
    assert (await ourside.run(at(61))).sent == 0
    assert len(outbox.sent) == 4

    # A new failure after the recovery is a new incident, emailed again.
    use_broker("broker", EXPIRED)
    assert (await ourside.run(at(76))).sent == 0
    assert (await ourside.run(at(91))).sent == 2
    assert [i[4] for i in incidents(owner_sql)] == [True, False]
    assert [m.subject for m in outbox.sent[4:]] == [ourside.FAILING_SUBJECT] * 2
    # Staff only, ever.
    assert {m.to[0] for m in outbox.sent} == set(STAFF)
    assert [s for s, _, _ in lines(owner_sql)] == ["failing"] * 2 + ["working"] * 2 + [
        "failing"
    ] * 2


async def test_3a_3_ourside_customers_keep_everything_and_are_told_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """#236's behaviour through an incident: the connection keeps its status, health, checks
    and last check time, no run, audit row or notification is written for the workspace, and
    no email reaches anyone but staff."""
    tenant, connection, _ = await healthy_connection(client, login, "oa-keep@example.com")
    before, done = owner_sql(STATE, connection), history(owner_sql, tenant, connection)
    use_broker("process", sts_error("InvalidClientTokenId", 403))
    await run_checks((tenant, connection))
    await ourside.run(at(1))
    assert (await ourside.run(at(16))).access == "failing"
    assert incidents(owner_sql) == [
        ("broker_credentials", "broker_role", "InvalidClientTokenId", 1, False)
    ]
    assert owner_sql(STATE, connection) == before
    assert history(owner_sql, tenant, connection) == done
    assert {m.to[0] for m in outbox.sent} == set(STAFF)


async def test_3a_3_ourside_the_count_is_of_workspaces_stopped_on_our_side(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review N5: the workspaces counted are those whose check our own access stopped (the
    queued checks that recorded a signal), not every check that failed meanwhile: another
    workspace's check that failed for its own reason is not one of them."""
    tenant, connection, _ = await healthy_connection(client, login, "oa-count@example.com")
    use_broker("broker", EXPIRED)
    await run_checks((tenant, connection))
    # Then another workspace's check fails for its own reason (in the queue, as A2 reads it).
    other = owner_sql(
        "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status) "
        "VALUES ('connections', 'connectors:connection.check', %s, 'todo') RETURNING id",
        json.dumps({"tenant_id": str(uuid.uuid4()), "connection_id": str(uuid.uuid4())}),
    )[0][0]
    owner_sql("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = %s", other)
    owner_sql("UPDATE procrastinate_jobs SET status = 'failed', attempts = 1 WHERE id = %s", other)
    await ourside.run(at(1))
    assert (await ourside.run(at(16))).sent == 2
    assert [i[3] for i in incidents(owner_sql)] == [1]


async def test_3a_3_ourside_a_workspace_stopped_twice_is_counted_once(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review N13: a workspace whose check was retried (the same job, twice) and whose second
    connection was stopped too (another job) is one workspace in the count."""
    tenant = str(uuid.uuid4())
    job = (
        "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status) "
        "VALUES ('connections', 'connectors:connection.check', %s, 'failed') RETURNING id"
    )
    jobs = [
        owner_sql(job, json.dumps({"tenant_id": tenant, "connection_id": str(uuid.uuid4())}))[0][0]
        for _ in range(2)
    ]
    for minutes, job_id in ((1, jobs[0]), (3, jobs[0]), (5, jobs[1])):
        owner_sql(
            "INSERT INTO ourside_signal (id, at, source, outcome, kind, hop, code, job_id) "
            "VALUES (%s, %s, 'check', 'refused', 'broker_credentials', 'assume_role', "
            "'ExpiredToken', %s)",
            uuid.uuid4(),
            at(minutes),
            job_id,
        )
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    assert (await ourside.run(at(15))).sent == 2
    assert [i[3] for i in incidents(owner_sql)] == [1]
    assert "Workspaces whose connection check failed on our side since then: 1" in (
        outbox.sent[0].text
    )


async def test_3a_3_ourside_one_customers_access_denied_alerts_no_staff(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """A customer's role refusing us (AccessDenied) is that customer's answer, never ours: no
    signal, no incident, no staff email (the customer's own connection alert is #236's)."""
    from cloudoptics.notifications import jobs as notification_jobs

    queued: list[str] = []

    async def record(app: Any, name: str, lock: str, **kwargs: Any) -> None:
        queued.append(name)

    # The workspace's own connection alert is queued (#236), not run here.
    monkeypatch.setattr(notification_jobs, "defer_once", record)
    tenant, connection, _ = await healthy_connection(client, login, "oa-denied@example.com")
    use_broker()
    Broken.customer = sts_error("AccessDenied", 403)
    await run_checks((tenant, connection))
    assert owner_sql(STATE, connection)[0][0] == "failed"  # the customer's answer, as before
    assert queued == ["notifications:connection.alert"]
    for minutes in (1, 16, 31):
        swept = await ourside.run(at(minutes))
        assert (swept.access, swept.probe, swept.sent) == ("working", "ok", 0)
    assert owner_sql("SELECT outcome FROM ourside_signal WHERE source = 'check'") == []
    assert incidents(owner_sql) == [] and outbox.sent == []


async def test_3a_3_ourside_one_workspace_throttled_alerts_no_staff(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """One workspace's ThrottlingException is AWS saying "not now" to that check, never our
    credentials failing: recorded as no answer, which opens nothing."""
    tenant, connection, _ = await healthy_connection(client, login, "oa-throttle@example.com")
    use_broker()
    Broken.customer = sts_error("ThrottlingException", 400)
    await run_checks((tenant, connection))
    for minutes in (1, 16, 31):
        assert (await ourside.run(at(minutes))).sent == 0
    assert owner_sql("SELECT count(*) FROM ourside_signal WHERE outcome = 'refused'") == [(0,)]
    assert incidents(owner_sql) == [] and outbox.sent == []


def roles_anywhere(expires: datetime, **kw: Any) -> RolesAnywhereCredentials:
    pem, key, _ = certificate(expires)
    return RolesAnywhereCredentials(
        certificate=pem,
        private_key=key,
        trust_anchor_arn=TRUST_ANCHOR,
        profile_arn=PROFILE,
        role_arn=BROKER,
        **kw,
    )


async def test_3a_3_ourside_roles_anywhere_certificate_expired_is_ours(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """With Roles Anywhere, an expired certificate fails CreateSession before any call: the
    alert names Roles Anywhere and the code, and when the certificate expired."""
    pem, key, expires = certificate(START - timedelta(hours=1))
    monkeypatch.setattr(staff, "roles_anywhere_certificate", pem)
    credentials = RolesAnywhereCredentials(
        certificate=pem,
        private_key=key,
        trust_anchor_arn=TRUST_ANCHOR,
        profile_arn=PROFILE,
        role_arn=BROKER,
        clock=lambda: START,
    )
    service.set_session_factory(SessionFactory(credentials=credentials, make_session=Broken))
    assert (await ourside.run(at(0))).probe == "refused"
    swept = await ourside.run(at(15))
    assert (swept.access, swept.sent) == ("failing", 2)
    assert incidents(owner_sql) == [
        ("roles_anywhere", "create_session", "CertificateExpired", 0, False)
    ]
    text = outbox.sent[0].text
    assert "IAM Roles Anywhere gave us no session (CertificateExpired at create_session)" in text
    assert f"roles-anywhere (certificate expires {expires:%Y-%m-%d %H:%M} UTC)" in text
    assert "BEGIN CERTIFICATE" not in text and "PRIVATE KEY" not in text


async def test_3a_3_ourside_a_check_stopped_by_roles_anywhere_is_recorded(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, staff: Settings
) -> None:
    """Review R-M5: a queued check that IAM Roles Anywhere gave no session is recorded (the
    check, the call, the code and its job), as a refused broker renewal is."""
    tenant, connection, _ = await healthy_connection(client, login, "oa-ra-check@example.com")
    credentials = roles_anywhere(START - timedelta(hours=1), clock=lambda: START)
    service.set_session_factory(SessionFactory(credentials=credentials, make_session=Broken))
    await run_checks((tenant, connection))
    assert owner_sql(
        "SELECT source, outcome, kind, hop, code, job_id IS NOT NULL FROM ourside_signal"
    ) == [("check", "refused", "roles_anywhere", "create_session", "CertificateExpired", True)]


# --- what only our own call can fail (review B1, S4) ---------------------------------------------


async def test_3a_3_ourside_no_broker_credentials_at_all_is_ours(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R1: the key is gone from the environment, so every call fails with botocore's
    NoCredentialsError. GetCallerIdentity needs no permission, so only our own credentials or
    configuration can fail it: an incident after two sweeps, and the customer is left as it
    was."""
    tenant, connection, _ = await healthy_connection(client, login, "oa-nokey@example.com")
    before = owner_sql(STATE, connection)
    use_broker("process", NoCredentialsError())
    await run_checks((tenant, connection))
    # The check saw it first, at the AssumeRole: refused too, as the sweep sees it (review N10).
    assert owner_sql(
        "SELECT DISTINCT outcome, kind, hop, code FROM ourside_signal WHERE source = 'check'"
    ) == [("refused", "broker_credentials", "assume_role", "NoCredentialsError")]
    swept = [await ourside.run(at(m)) for m in (0, 15)]
    assert [s.probe for s in swept] == ["refused", "refused"]
    assert incidents(owner_sql) == [
        ("broker_credentials", "get_caller_identity", "NoCredentialsError", 1, False)
    ]
    assert "our broker credentials failed (NoCredentialsError at get_caller_identity)" in (
        outbox.sent[0].text
    )
    assert owner_sql(STATE, connection) == before


async def test_3a_3_ourside_an_unreadable_roles_anywhere_key_is_ours(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """Review R2: a bad rotation left a private key that cannot be read, so the session factory
    cannot be built (ValueError) and every AWS call fails: ours."""
    pem, _, _ = certificate(START + timedelta(days=30))
    monkeypatch.setattr(staff, "broker_credentials", "roles_anywhere")
    monkeypatch.setattr(staff, "roles_anywhere_certificate", pem)
    monkeypatch.setattr(staff, "roles_anywhere_private_key", SecretStr("not a key"))
    monkeypatch.setattr(staff, "roles_anywhere_trust_anchor_arn", TRUST_ANCHOR)
    monkeypatch.setattr(staff, "roles_anywhere_profile_arn", PROFILE)
    monkeypatch.setattr(staff, "roles_anywhere_role_arn", BROKER)
    service.set_session_factory(None)
    swept = [await ourside.run(at(m)) for m in (0, 15)]
    assert [s.probe for s in swept] == ["refused", "refused"]
    assert incidents(owner_sql) == [
        ("broker_credentials", "get_caller_identity", "ValueError", 0, False)
    ]
    assert swept[1].sent == 2


async def test_3a_3_ourside_our_wrong_secret_is_ours_and_never_the_customers(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """Review R3 and S4: without a broker role our access key signs the customer's AssumeRole
    itself; a wrong secret key is SignatureDoesNotMatch (IAM, "Troubleshoot Signature Version 4
    signing"). It is about our signature: the customer's connection keeps everything and no
    connection alert is queued for them, and staff are alerted."""
    from cloudoptics.notifications import jobs as notification_jobs

    queued: list[str] = []

    async def record(app: Any, name: str, lock: str, **kwargs: Any) -> None:
        queued.append(name)

    monkeypatch.setattr(notification_jobs, "defer_once", record)
    tenant, connection, _ = await healthy_connection(client, login, "oa-secret@example.com")
    before, done = owner_sql(STATE, connection), history(owner_sql, tenant, connection)
    Broken.who, Broken.fault = "process", sts_error("SignatureDoesNotMatch", 403)
    service.set_session_factory(SessionFactory(make_session=Broken))
    await run_checks((tenant, connection))
    assert owner_sql(STATE, connection) == before
    assert history(owner_sql, tenant, connection) == done
    assert queued == []
    swept = [await ourside.run(at(m)) for m in (0, 15)]
    assert [s.probe for s in swept] == ["refused", "refused"]
    assert incidents(owner_sql) == [
        ("broker_credentials", "get_caller_identity", "SignatureDoesNotMatch", 1, False)
    ]


#: The sweep's own call: every failure but no answer is ours (GetCallerIdentity needs no
#: permission). (case, the failure, what it is: outcome, kind, hop, code)
PROBED: list[tuple[str, BaseException, tuple[str, str | None, str, str]]] = [
    (
        "no_credentials",
        NoCredentialsError(),
        ("refused", "broker_credentials", "get_caller_identity", "NoCredentialsError"),
    ),
    (
        "factory_cannot_be_built",
        ValueError("Could not deserialize key data"),
        ("refused", "broker_credentials", "get_caller_identity", "ValueError"),
    ),
    (
        "wrong_secret",
        sts_error("SignatureDoesNotMatch", 403),
        ("refused", "broker_credentials", "get_caller_identity", "SignatureDoesNotMatch"),
    ),
    (
        "denied_although_it_needs_no_permission",
        sts_error("AccessDenied", 403),
        ("refused", "broker_credentials", "get_caller_identity", "AccessDenied"),
    ),
    (
        "unreachable",
        unreachable(),
        ("no_answer", None, "get_caller_identity", "EndpointConnectionError"),
    ),
    (
        "sts_unavailable",
        sts_error("ServiceUnavailable", 503),
        ("no_answer", None, "get_caller_identity", "ServiceUnavailable"),
    ),
    (
        "renewal_in_progress",
        RenewalInProgress("the broker's credentials are being renewed"),
        ("no_answer", None, "broker_session", "RenewalInProgress"),
    ),
    (
        "a_timeout_of_our_own_call",
        TimeoutError(),
        ("no_answer", None, "get_caller_identity", "TimeoutError"),
    ),
    (
        "renewal_throttled",
        BrokerRenewalError(sts_error("ThrottlingException", 400).response, "AssumeRole"),
        ("no_answer", None, "broker_role", "ThrottlingException"),
    ),
    (
        "renewal_refused",
        BrokerRenewalError(sts_error("AccessDenied", 403).response, "AssumeRole"),
        ("refused", "broker_credentials", "broker_role", "AccessDenied"),
    ),
]


@pytest.mark.parametrize(("case", "error", "expected"), PROBED, ids=[c[0] for c in PROBED])
def test_3a_3_ourside_the_sweeps_own_call_fails_only_ours_or_unanswered(  # type: ignore[no-untyped-def]
    case: str, error: BaseException, expected
) -> None:
    found = ourside.probed(error)
    assert (found.outcome, found.kind, found.hop, found.code) == expected, case


# --- no answer from AWS (review B2, S1) ----------------------------------------------------------


async def test_3a_3_ourside_aws_not_answering_for_four_sweeps_is_an_incident(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, caplog
) -> None:
    """Review R4: STS unreachable from our worker. Customers' data stops as surely as when our
    credentials are refused, so four sweeps in a row with no answer (45 minutes from the first)
    open an incident of its own; a 90-minute outage is emailed within an hour of its start."""
    assert ourside.FAILED_SWEEPS == 4
    use_broker("broker", unreachable())
    caplog.set_level(logging.WARNING, logger="cloudoptics.connectors.ourside")
    for minutes in (0, 15, 30):
        swept = await ourside.run(at(minutes))
        assert (swept.probe, swept.access, swept.sent) == ("no_answer", "unknown", 0)
    assert incidents(owner_sql) == []
    assert (
        "our own AWS access: the check of our credentials got no answer: EndpointConnectionError"
        in caplog.text
    )
    opened = await ourside.run(at(45))
    assert (opened.status, opened.access, opened.sent) == ("sent", "failing", 2)
    assert incidents(owner_sql) == [
        ("no_answer", "get_caller_identity", "EndpointConnectionError", 0, False)
    ]
    email = outbox.sent[0]
    assert (
        email.subject == ourside.NO_ANSWER_SUBJECT == "AWS is not answering our own calls (RB-34)"
    )
    for part in (
        "AWS gave no answer to our own calls (EndpointConnectionError at get_caller_identity)",
        f"Since: {utc(at(0))}",
        "EndpointConnectionError at get_caller_identity: 4",
        "docs/11g RB-34",
    ):
        assert part in email.text, part
    for minutes in (60, 75, 90):
        assert (await ourside.run(at(minutes))).sent == 0
    use_broker()
    back = await ourside.run(at(105))
    assert (back.access, back.sent) == ("working", 2)
    assert f"worked at {utc(at(105))}" in outbox.sent[2].text
    assert [i[4] for i in incidents(owner_sql)] == [True]


async def test_3a_3_ourside_only_a_sweep_that_worked_starts_the_count_again(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review S5: the count is of sweeps in a row whose own call failed, refused or with no
    answer; only one that worked starts it again. Three sweeps with no answer and then a
    refused one are four failing sweeps: an incident (before, the refusal started the count
    again, and neither threshold was ever met)."""
    plan: list[tuple[int, BaseException | None]] = [
        (0, unreachable()),
        (15, unreachable()),
        (30, unreachable()),
        (45, None),  # worked: the count starts again
        (60, unreachable()),
        (75, unreachable()),
        (90, unreachable()),
    ]
    for minutes, fault in plan:
        use_broker("broker", fault)
        assert (await ourside.run(at(minutes))).sent == 0, minutes
    assert incidents(owner_sql) == []
    use_broker("broker", sts_error("InvalidClientTokenId", 403))
    assert (await ourside.run(at(105))).sent == 2
    assert incidents(owner_sql) == [
        ("broker_credentials", "get_caller_identity", "InvalidClientTokenId", 0, False)
    ]
    assert owner_sql("SELECT started_at FROM ourside_incident") == [(at(60),)]


async def test_3a_3_ourside_every_sweep_failing_opens_whatever_the_mix(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R10 (S5): every sweep's own call fails, refused and with no answer in turn (a
    flaky way out while our key is refused). Neither threshold alone is met, but four failing
    sweeps in a row are an incident, at the 4th; the email lists both kinds of failure. Three
    hours of it is still one incident and one email per address."""
    refused = sts_error("InvalidClientTokenId", 403)
    for i, minutes in enumerate(range(0, 181, 15)):
        use_broker("broker", refused if i % 2 == 0 else unreachable())
        swept = await ourside.run(at(minutes))
        assert swept.sent == (2 if minutes == 45 else 0), minutes
    assert incidents(owner_sql) == [
        ("no_answer", "get_caller_identity", "EndpointConnectionError", 0, False)
    ]
    assert owner_sql("SELECT started_at FROM ourside_incident") == [(at(0),)]
    text = outbox.sent[0].text
    assert "InvalidClientTokenId at get_caller_identity: 2" in text
    assert "EndpointConnectionError at get_caller_identity: 2" in text


class SlowRefusal(Broken):
    """Our identity's AssumeRole of the broker role takes half a second, then ``Broken``'s
    fault: another caller arrives while it is in flight."""

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
        sts = super().client(service, region_name, config)
        if self.key != "process":
            return sts

        class Slow:
            def assume_role(self, **kw: Any) -> Any:
                time.sleep(0.5)
                return sts.assume_role(**kw)

            def get_caller_identity(self) -> Any:
                return sts.get_caller_identity()

        return Slow()


async def test_3a_3_ourside_a_refusal_seen_while_another_caller_renews_is_refused(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R11 (S5): our key refused and nothing usable held. Another job is renewing the
    broker role when the sweep asks, so the sweep waits for that renewal; when it is refused,
    the sweep gets the same refusal (before, a timeout, which read as no answer)."""
    Broken.who, Broken.fault = "process", sts_error("InvalidClientTokenId", 403)
    factory = SessionFactory(broker_role_arn=BROKER, make_session=SlowRefusal, clock=lambda: NOW)
    service.set_session_factory(factory)
    errors: list[BaseException] = []

    def other_job() -> None:
        try:
            factory.broker_client("kms", "eu-west-2")
        except BaseException as exc:  # the test reports it
            errors.append(exc)

    renewer = threading.Thread(target=other_job)
    renewer.start()
    await asyncio.sleep(0.1)
    found = await ourside.probe()
    renewer.join(5)
    assert [type(e) for e in errors] == [BrokerRenewalError]
    assert found[0] == "refused"
    assert found[1] == ourside.Fault(
        "refused", "broker_credentials", "broker_role", "InvalidClientTokenId"
    )


async def test_3a_3_ourside_checks_with_no_answer_are_not_sweeps(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """The no-answer count is of the sweep's own calls: the checks that got no answer meanwhile
    (recorded, and counted in the workspace line) never bring the email forward, so it still
    comes at the 4th sweep, 45 minutes after the first."""
    use_broker("broker", unreachable())
    for minutes in (0, 15, 30):
        for late in (2, 4, 6, 8, 10):
            signal(owner_sql, minutes + late, "no_answer", "EndpointConnectionError", "check")
        assert (await ourside.run(at(minutes))).sent == 0, minutes
    assert incidents(owner_sql) == []
    assert (await ourside.run(at(45))).sent == 2
    assert [i[0] for i in incidents(owner_sql)] == ["no_answer"]


async def test_3a_3_ourside_aws_not_now_at_the_renewal_is_no_answer(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R5 and S1: AWS "not now" at the broker role's renewal (503 here) is no answer, as
    the same 503 on GetCallerIdentity is: never "our broker credentials were refused"."""
    use_broker("process", sts_error("ServiceUnavailable", 503))
    swept = [await ourside.run(at(m)) for m in (0, 15)]
    assert [s.probe for s in swept] == ["no_answer", "no_answer"]
    assert incidents(owner_sql) == [] and outbox.sent == []
    assert (
        owner_sql("SELECT outcome, hop, code FROM ourside_signal ORDER BY at")
        == [("no_answer", "broker_role", "ServiceUnavailable")] * 2
    )


@pytest.mark.parametrize(
    ("answer", "code", "not_now"),
    [
        (503, "HTTP 503", True),
        (500, "HTTP 500", True),
        (429, "HTTP 429", True),
        (403, "HTTP 403", False),
        (httpx.ConnectError("x"), "ConnectError", True),
        (httpx.ReadTimeout("x"), "ReadTimeout", True),
        (httpx.RemoteProtocolError("x"), "RemoteProtocolError", True),
        (httpx.UnsupportedProtocol("x"), "UnsupportedProtocol", False),
    ],
    ids=str,
)
def test_3a_3_ourside_roles_anywhere_not_now_or_unreachable_is_no_answer(
    answer: int | Exception, code: str, not_now: bool
) -> None:
    """Review S1: IAM Roles Anywhere answering 429 or 5xx, or not reachable, is no answer, as
    for STS; any other status (403: the certificate or the trust anchor) is a refusal."""

    def post(url: str, headers: dict[str, str], body: bytes) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={"message": "no"})

    credentials = roles_anywhere(START + timedelta(days=30), post=post, clock=lambda: START)
    with pytest.raises(RolesAnywhereError) as caught:
        credentials.fetch()
    assert (caught.value.code, caught.value.not_now) == (code, not_now)
    found = ourside.probed(caught.value)
    outcome = "no_answer" if not_now else "refused"
    assert (found.outcome, found.hop, found.code) == (outcome, "create_session", code)


# --- the threshold ----------------------------------------------------------------------------


def signal(  # type: ignore[no-untyped-def]
    owner_sql,
    minutes: float,
    outcome: str = "refused",
    code: str = "ExpiredToken",
    source: str | None = None,
) -> None:
    """A signal ``minutes`` after the test's start, as a check (a refusal) or the sweep (a call
    that worked or got no answer) writes it."""
    owner_sql(
        "INSERT INTO ourside_signal (id, at, source, outcome, kind, hop, code) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        uuid.uuid4(),
        at(minutes),
        source or ("check" if outcome == "refused" else "sweep"),
        outcome,
        "broker_credentials" if outcome == "refused" else None,
        "assume_role" if outcome == "refused" else "get_caller_identity",
        None if outcome == "ok" else code,
    )


async def test_3a_3_ourside_refused_for_10_minutes_with_no_other_sweep_between(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """The threshold: the sweep's own call refused, and refusals back to one at least
    ``PERSIST`` (10 minutes) earlier with no sweep between that was not refused (one that
    worked, or got no answer, starts the count again)."""
    assert timedelta(minutes=10) == ourside.PERSIST
    use_broker("broker", EXPIRED)

    # 9 minutes 59 seconds after a check was refused: not yet. Exactly 10: now.
    signal(owner_sql, 0)
    assert (await ourside.run(at(10 - 1 / 60))).probe == "refused"
    assert incidents(owner_sql) == []
    assert (await ourside.run(at(10))).sent == 2
    assert len(incidents(owner_sql)) == 1
    clear(owner_sql)

    # A sweep that worked between two refusals starts the count again.
    signal(owner_sql, 0)
    signal(owner_sql, 5, "ok")
    assert (await ourside.run(at(12))).access == "unknown"
    assert incidents(owner_sql) == []
    assert (await ourside.run(at(22))).access == "failing"
    clear(owner_sql)

    # So does a sweep that got no answer (review N1).
    signal(owner_sql, 0)
    signal(owner_sql, 5, "no_answer", "EndpointConnectionError")
    assert (await ourside.run(at(12))).access == "unknown"
    assert incidents(owner_sql) == []
    assert (await ourside.run(at(22))).access == "failing"
    clear(owner_sql)

    # A check that got no answer does not: only the sweeps' own calls start it again.
    signal(owner_sql, 0)
    signal(owner_sql, 5, "no_answer", "EndpointConnectionError", source="check")
    assert (await ourside.run(at(10))).access == "failing"


async def test_3a_3_ourside_two_one_off_refusals_open_nothing(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R6 (N1): two one-off refusals 12 minutes apart, the sweep between them getting no
    answer and the next one working, are not an outage: no incident, no email."""
    use_broker("broker", unreachable())
    signal(owner_sql, 0, code="RequestExpired")
    signal(owner_sql, 12, code="RequestExpired")
    assert (await ourside.run(at(12))).probe == "no_answer"
    use_broker()
    assert (await ourside.run(at(15))).probe == "ok"
    assert incidents(owner_sql) == [] and outbox.sent == []


async def test_3a_3_ourside_checks_refused_while_our_own_call_works_open_nothing(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R7, a known limit (ADR-029 §8): the sweep's own call working is what ends and
    prevents an incident, so a failure only in another process (the API's scan route, a second
    worker) is never emailed; RB-34's daily A1 and A2 are what see it."""
    use_broker()
    for minutes in range(1, 60, 2):
        signal(owner_sql, minutes)
    for minutes in (0, 15, 30, 45, 60):
        assert (await ourside.run(at(minutes))).access == "working"
    assert incidents(owner_sql) == []


async def test_3a_3_ourside_an_open_incident_ends_only_when_our_credentials_work(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """No answer from AWS (unreachable) is not "working again": the incident stays open, and
    only a check of our credentials that works ends it."""
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    assert (await ourside.run(at(15))).access == "failing"
    use_broker("broker", unreachable())
    assert (await ourside.run(at(30))).access == "failing"
    assert [i[4] for i in incidents(owner_sql)] == [False]
    use_broker()
    assert (await ourside.run(at(45))).access == "working"
    assert [i[4] for i in incidents(owner_sql)] == [True]


async def test_3a_3_ourside_an_open_incident_counts_the_workspaces_again(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R-M7: each sweep while it lasts counts the workspaces again, so the "working
    again" email counts those stopped after the incident opened too."""
    t1, c1, _ = await healthy_connection(client, login, "oa-again-1@example.com")
    t2, c2, _ = await healthy_connection(client, login, "oa-again-2@example.com")
    use_broker("broker", EXPIRED)
    await run_checks((t1, c1))
    await ourside.run(at(1))
    await ourside.run(at(16))
    assert [i[3] for i in incidents(owner_sql)] == [1]
    await run_checks((t2, c2))
    await ourside.run(at(31))
    use_broker()
    await ourside.run(at(46))
    assert [i[3] for i in incidents(owner_sql)] == [2]
    assert "failed on our side meanwhile: 2" in outbox.sent[-1].text


#: The checks' failures (``ourside.note``): (case, the failure, what is recorded: outcome,
#: kind, hop, code; None when nothing is)
CLASSIFIED: list[tuple[str, BaseException, tuple[str, str | None, str, str] | None]] = [
    (
        "customer_assume_role_signed_with_expired_token",
        CouldNotCheck("assume_role", "ExpiredToken", ours="assume_role"),
        ("refused", "broker_credentials", "assume_role", "ExpiredToken"),
    ),
    (
        "broker_renewal_refused",
        CouldNotCheck("assume_role", "AccessDenied", ours="broker_role"),
        ("refused", "broker_credentials", "broker_role", "AccessDenied"),
    ),
    (
        "no_answer_at_the_customers_assume_role",
        CouldNotCheck("assume_role", "ThrottlingException"),
        ("no_answer", None, "assume_role", "ThrottlingException"),
    ),
    (
        "roles_anywhere_403",
        RolesAnywhereError("CreateSession failed: HTTP 403 x", code="HTTP 403"),
        ("refused", "roles_anywhere", "create_session", "HTTP 403"),
    ),
    (
        "roles_anywhere_503",
        RolesAnywhereError("CreateSession failed: HTTP 503 x", code="HTTP 503", not_now=True),
        ("no_answer", None, "create_session", "HTTP 503"),
    ),
    (
        "roles_anywhere_unreachable",
        RolesAnywhereError("CreateSession failed: ConnectError", code="ConnectError", not_now=True),
        ("no_answer", None, "create_session", "ConnectError"),
    ),
    (
        "renewal_raised_outside_validation",
        BrokerRenewalError(sts_error("InvalidClientTokenId", 403).response, "AssumeRole"),
        ("refused", "broker_credentials", "broker_role", "InvalidClientTokenId"),
    ),
    (
        "renewal_throttled",
        BrokerRenewalError(sts_error("ThrottlingException", 400).response, "AssumeRole"),
        ("no_answer", None, "broker_role", "ThrottlingException"),
    ),
    (
        "renewal_unavailable",
        BrokerRenewalError(sts_error("ServiceUnavailable", 503).response, "AssumeRole"),
        ("no_answer", None, "broker_role", "ServiceUnavailable"),
    ),
    (
        "kms_decrypt_with_our_expired_token",
        ClientError({"Error": {"Code": "ExpiredTokenException", "Message": "x"}}, "Decrypt"),
        ("refused", "broker_credentials", "decrypt", "ExpiredTokenException"),
    ),
    (
        "our_wrong_secret",
        sts_error("SignatureDoesNotMatch", 403),
        ("refused", "broker_credentials", "assume_role", "SignatureDoesNotMatch"),
    ),
    ("customer_role_refused_outright", sts_error("AccessDenied", 403), None),
    ("later_check_not_now", CouldNotCheck("cost_explorer", "Throttling"), None),
    ("later_check_unreachable", CouldNotCheck("cost_explorer", "EndpointConnectionError"), None),
    ("anything_else", RuntimeError("boom"), None),
    # Review N12: a timeout of another provider's check (Azure, DigitalOcean, Google Cloud go
    # through the same jobs) is not our AWS access: only the session factory's wait is.
    ("another_providers_timeout", TimeoutError(), None),
    (
        "the_factorys_wait",
        RenewalInProgress("renewing"),
        ("no_answer", None, "broker_session", "RenewalInProgress"),
    ),
    # Review N10: no credentials of ours to sign the AssumeRole with.
    (
        "no_credentials_at_the_assume_role",
        CouldNotCheck("assume_role", "NoCredentialsError", ours="assume_role"),
        ("refused", "broker_credentials", "assume_role", "NoCredentialsError"),
    ),
]


@pytest.mark.parametrize(("case", "error", "expected"), CLASSIFIED, ids=[c[0] for c in CLASSIFIED])
def test_3a_3_ourside_only_our_own_hop_is_ours(case: str, error: BaseException, expected) -> None:  # type: ignore[no-untyped-def]
    found = ourside.classify(error)
    got = None if found is None else (found.outcome, found.kind, found.hop, found.code)
    assert got == expected, case


def test_3a_3_ourside_validation_marks_only_our_hop_as_ours() -> None:
    """``validation._answered`` at the AssumeRole: a refused renewal of the broker's own
    credentials is the broker role's hop, a code about the credentials that signed the
    customer's AssumeRole is that hop (our wrong secret too, review S4), AWS "not now" at the
    renewal is no hop of ours (review S1), and the customer's AccessDenied is an answer."""
    from cloudoptics.connectors import validation

    def raised(exc: Exception, check: str = "assume_role") -> CouldNotCheck | None:
        try:
            validation._answered(exc, check)
        except CouldNotCheck as caught:
            return caught
        return None

    renewal = BrokerRenewalError(sts_error("AccessDenied", 403).response, "AssumeRole")
    assert getattr(raised(renewal), "ours", "") == "broker_role"
    assert getattr(raised(EXPIRED), "ours", "") == "assume_role"
    assert getattr(raised(sts_error("SignatureDoesNotMatch", 403)), "ours", "") == "assume_role"
    throttled = BrokerRenewalError(sts_error("ThrottlingException", 400).response, "AssumeRole")
    assert getattr(raised(throttled), "ours", "") is None
    assert getattr(raised(sts_error("Throttling", 400)), "ours", "") is None
    assert raised(sts_error("AccessDenied", 403)) is None  # an answer: the customer's
    # No credentials of ours at all to sign it with (review N10).
    assert getattr(raised(NoCredentialsError()), "ours", "") == "assume_role"
    assert getattr(raised(PartialCredentialsError(provider="env", cred_var="x")), "ours", "") == (
        "assume_role"
    )
    # Made as the customer's role, a code about the caller's credentials is theirs (#236 N1).
    assert raised(sts_error("OptInRequired", 403), "cost_explorer") is None
    assert raised(sts_error("SignatureDoesNotMatch", 403), "cost_explorer") is None


async def test_3a_3_ourside_a_signal_that_cannot_be_written_never_changes_the_check(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, staff: Settings, monkeypatch, caplog
) -> None:
    """Recording is best effort: when it fails, the check still fails with AWS's code (the
    queue retries it) and the log names the error's type only."""
    from cloudoptics.connectors import jobs

    tenant, connection, _ = await healthy_connection(client, login, "oa-unwritten@example.com")
    use_broker("broker", EXPIRED)

    def no_database() -> Any:
        raise OSError("database gone")

    monkeypatch.setattr(ourside, "get_sessionmaker", no_database)
    caplog.set_level(logging.WARNING, logger="cloudoptics.connectors.ourside")
    with pytest.raises(CouldNotCheck):
        await jobs.check_connection(tenant, connection)
    assert "our own AWS access: a refusal was not recorded: OSError" in caplog.text
    assert "database gone" not in caplog.text


async def test_3a_3_ourside_a_renewal_refused_early_is_recorded(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review N7: the broker role's renewal refused while its current session still works is
    logged as "broker credentials not renewed" and recorded at the time it happened, minutes
    before the outage; a renewal that got no answer is not (the sweep's own call sees that)."""
    clock = [NOW]
    Broken.who, Broken.fault = "broker", None
    service.set_session_factory(
        SessionFactory(broker_role_arn=BROKER, make_session=Broken, clock=lambda: clock[0])
    )
    assert (await ourside.run(NOW)).probe == "ok"  # the broker role's session, for an hour
    clock[0] = NOW + timedelta(minutes=56)  # inside the 5 minutes before it expires
    Broken.who, Broken.fault = "process", sts_error("AccessDenied", 403)
    assert (await ourside.run(clock[0])).probe == "ok"  # the current session still works
    clock[0] = NOW + timedelta(minutes=57)
    Broken.fault = sts_error("ServiceUnavailable", 503)
    assert (await ourside.run(clock[0])).probe == "ok"
    assert owner_sql(
        "SELECT at, outcome, kind, hop, code FROM ourside_signal WHERE source = 'renewal'"
    ) == [
        (
            NOW + timedelta(minutes=56),
            "refused",
            "broker_credentials",
            "broker_role",
            "AccessDenied",
        )
    ]
    assert incidents(owner_sql) == [] and outbox.sent == []


async def test_3a_3_ourside_a_renewal_refused_between_sweeps_keeps_its_own_time(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review N7: a renewal refused by another caller between two sweeps (a check, at minute
    56) is recorded at minute 56, not when the next sweep reads it (minute 58), so the refusal
    run starts when the failure did."""
    clock = [NOW]
    Broken.who, Broken.fault = "broker", None
    factory = SessionFactory(broker_role_arn=BROKER, make_session=Broken, clock=lambda: clock[0])
    service.set_session_factory(factory)
    assert (await ourside.run(at(0))).probe == "ok"
    clock[0] = NOW + timedelta(minutes=56)
    Broken.who, Broken.fault = "process", sts_error("AccessDenied", 403)
    factory.broker_client("sts", "eu-west-2").get_caller_identity()  # a check, between sweeps
    clock[0] = NOW + timedelta(minutes=58)
    Broken.fault = None  # renewed by the next caller
    # The worker's clock (NOW) is not the database's (START): the row is placed by its age,
    # two minutes before this sweep, on the database's clock (review N9).
    assert (await ourside.run(at(58))).probe == "ok"
    assert owner_sql("SELECT at, source, code FROM ourside_signal WHERE outcome = 'refused'") == [
        (at(56), "renewal", "AccessDenied")
    ]


async def test_3a_3_ourside_a_renewal_refusal_outlives_a_failed_sweep(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """Review N8: a sweep whose transaction fails gives the renewal refusals it took back to
    the session factory, so the next sweep records them, at the time they happened."""
    clock = [NOW]
    Broken.who, Broken.fault = "broker", None
    factory = SessionFactory(broker_role_arn=BROKER, make_session=Broken, clock=lambda: clock[0])
    service.set_session_factory(factory)
    assert (await ourside.run(at(0))).probe == "ok"
    clock[0] = NOW + timedelta(minutes=56)
    Broken.who, Broken.fault = "process", sts_error("AccessDenied", 403)
    factory.broker_client("sts", "eu-west-2").get_caller_identity()  # a check, between sweeps
    Broken.fault = None
    clock[0] = NOW + timedelta(minutes=57)

    async def broken(*_: Any) -> None:
        raise RuntimeError("the sweep's transaction failed")

    with monkeypatch.context() as patched:
        patched.setattr(ourside, "_decide", broken)
        with pytest.raises(RuntimeError):
            await ourside.run(at(57))
    assert owner_sql("SELECT count(*) FROM ourside_signal WHERE source = 'renewal'") == [(0,)]
    clock[0] = NOW + timedelta(minutes=58)
    assert (await ourside.run(at(58))).probe == "ok"
    assert owner_sql("SELECT at, source, code FROM ourside_signal WHERE outcome = 'refused'") == [
        (at(56), "renewal", "AccessDenied")
    ]


async def test_3a_3_ourside_the_sweep_keeps_the_databases_time(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """Review N9: one clock. The job's sweep records its call at the database's time, as the
    checks' rows are (``now()``), whatever the worker's own clock says (here 2030)."""

    class Skewed(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return datetime(2030, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(ourside, "datetime", Skewed)
    use_broker()
    assert await ourside.sweep(0) == "quiet"
    assert owner_sql(
        "SELECT source, at > now() - interval '5 minutes' AND at <= now() FROM ourside_signal"
    ) == [("sweep", True)]


# --- certificate expiry -------------------------------------------------------------------------


def certificate(expires: datetime) -> tuple[str, str, datetime]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "ourside-test")])
    expires = expires.astimezone(UTC).replace(microsecond=0)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(expires - timedelta(days=365))
        .not_valid_after(expires)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, private, expires


async def test_3a_3_ourside_certificate_warned_once_at_7_days_and_once_at_1_day(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    pem, _, expires = certificate(START + timedelta(days=30))
    monkeypatch.setattr(staff, "roles_anywhere_certificate", pem)
    use_broker()
    assert (await ourside.run(expires - timedelta(days=7, seconds=1))).sent == 0
    # Exactly 7 days out: one each; the next run, none.
    assert (await ourside.run(expires - timedelta(days=7))).sent == 2
    assert (await ourside.run(expires - timedelta(days=6))).sent == 0
    assert (await ourside.run(expires - timedelta(days=1, seconds=1))).sent == 0
    # 1 day out: one each; the next run, none.
    assert (await ourside.run(expires - timedelta(days=1))).sent == 2
    assert (await ourside.run(expires - timedelta(hours=2))).sent == 0
    # Expired: the outage alert covers it (CreateSession fails), not a third warning.
    assert (await ourside.run(expires + timedelta(minutes=1))).sent == 0
    subjects = [m.subject for m in outbox.sent]
    assert subjects == [ourside.CERTIFICATE_SUBJECTS[7]] * 2 + [ourside.CERTIFICATE_SUBJECTS[1]] * 2
    assert ourside.CERTIFICATE_SUBJECTS == {
        7: "Roles Anywhere certificate expires within 7 days (RB-34)",
        1: "Roles Anywhere certificate expires within 1 day (RB-34)",
    }
    assert f"expires at {expires:%Y-%m-%d %H:%M} UTC" in outbox.sent[0].text
    assert "BEGIN CERTIFICATE" not in outbox.sent[0].text
    # A new certificate is warned about again.
    pem2, _, expires2 = certificate(START + timedelta(days=60))
    monkeypatch.setattr(staff, "roles_anywhere_certificate", pem2)
    assert (await ourside.run(expires2 - timedelta(days=3))).sent == 2


async def test_3a_3_ourside_first_seen_within_a_day_sends_only_the_1_day_warning(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    pem, _, expires = certificate(START + timedelta(days=30))
    monkeypatch.setattr(staff, "roles_anywhere_certificate", pem)
    use_broker()
    assert (await ourside.run(expires - timedelta(hours=20))).sent == 2
    assert {m.subject for m in outbox.sent} == {ourside.CERTIFICATE_SUBJECTS[1]}


def test_3a_3_ourside_a_certificate_expiring_now_gets_no_warning() -> None:
    """At its expiry the certificate gets no third warning: CreateSession fails, which is the
    failing email. One second before, the 1-day warning is still due."""
    expires = START + timedelta(days=30)
    cert = ourside.Certificate(expires, "0123456789abcdef")
    assert ourside._warning_due(cert, expires) is None
    assert ourside._warning_due(cert, expires - timedelta(seconds=1)) == 1
    assert ourside._warning_due(cert, expires - timedelta(days=7)) == 7
    assert ourside._warning_due(cert, expires - timedelta(days=7, seconds=1)) is None


async def test_3a_3_ourside_iam_user_has_no_certificate_to_warn_about(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    use_broker()
    assert get_settings().uses_roles_anywhere is False
    swept = await ourside.run(at(0))
    assert (swept.status, swept.credentials, swept.sent) == ("quiet", "iam-user", 0)


# --- recipients and the email-once rules -------------------------------------------------------


async def test_3a_3_ourside_no_recipient_sends_nothing_records_it_and_the_next_run_does(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch, caplog
) -> None:
    """Review S2: with no staff address (staging may run without one), the sweep logs it and
    records it on the incident (RB-34's A5 shows it); once an address is set, the next sweep
    emails it."""
    monkeypatch.setattr(staff, "platform_admin_emails", " , ")
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    caplog.set_level(logging.WARNING, logger="cloudoptics.connectors.ourside")
    swept = await ourside.run(at(15))
    assert (swept.status, swept.access, swept.sent) == ("no_recipient", "failing", 0)
    assert "our own AWS access alert (failing): no staff address to email" in caplog.text
    assert outbox.sent == [] and lines(owner_sql) == []
    assert owner_sql("SELECT no_recipient FROM ourside_incident") == [(True,)]
    # Once a staff address is set, the next sweep emails it.
    monkeypatch.setattr(staff, "platform_admin_emails", " OPS-ONCALL@cloudoptics.example , ")
    assert (await ourside.run(at(30))).sent == 1
    assert [m.to for m in outbox.sent] == [["ops-oncall@cloudoptics.example"]]


async def test_3a_3_ourside_a_mailer_timeout_is_never_sent_again(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, caplog
) -> None:
    """EMAIL-ONCE's rules: a send with no clear answer may have gone, so it stays ``sending``
    and no later run sends it (no resend every 15 minutes); one Postmark certainly refused is
    tried again by the next run, once."""
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    outbox.hang = True
    caplog.set_level(logging.INFO)
    assert (await ourside.run(at(15))).sent == 0
    assert [status for _, _, status in lines(owner_sql)] == ["sending", "sending"]
    errors = owner_sql("SELECT error FROM staff_notification")
    assert all(e[0].startswith("outcome unknown: ") for e in errors)
    outbox.hang = False
    for minutes in (30, 45, 60):
        assert (await ourside.run(at(minutes))).sent == 0
    assert outbox.sent == [] and len(outbox.tried) == 2
    assert "@" not in caplog.text.replace("@example.com", "")


async def test_3a_3_ourside_a_refused_send_is_tried_again_by_the_next_run(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    outbox.refuse = True
    assert (await ourside.run(at(15))).sent == 0
    assert [status for _, _, status in lines(owner_sql)] == ["failed", "failed"]
    outbox.refuse = False
    assert (await ourside.run(at(30))).sent == 2
    assert (await ourside.run(at(45))).sent == 0
    assert len(outbox.tried) == 4 and len(outbox.sent) == 2
    assert [status for _, _, status in lines(owner_sql)] == ["sent", "sent"]


async def test_3a_3_ourside_a_refused_working_again_email_is_tried_again(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R8 (R-M3): a "working again" email Postmark certainly refused is tried again by
    the next sweep, within a day of the recovery."""
    assert timedelta(days=1) == ourside.WORKING_FOR
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    await ourside.run(at(15))
    use_broker()
    outbox.refuse = True
    assert (await ourside.run(at(30))).sent == 0
    outbox.refuse = False
    assert (await ourside.run(at(45))).sent == 2
    assert [m.subject for m in outbox.sent[2:]] == [ourside.WORKING_SUBJECT] * 2
    assert (await ourside.run(at(60))).sent == 0


async def test_3a_3_ourside_a_refused_working_again_email_outlives_a_new_incident(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review R9 (S3): a new incident opening the same day does not drop the last one's
    "working again" email that Postmark refused: every incident ended within a day is due."""
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    await ourside.run(at(15))  # incident 1 opens: emailed
    use_broker()
    outbox.refuse = True
    await ourside.run(at(30))  # incident 1 ends: "working again" refused
    use_broker("broker", EXPIRED)
    await ourside.run(at(45))
    await ourside.run(at(60))  # incident 2 opens: refused too
    outbox.refuse = False
    await ourside.run(at(75))
    assert (await ourside.run(at(90))).sent == 0
    subjects = [m.subject for m in outbox.sent]
    assert subjects.count(ourside.WORKING_SUBJECT) == 2
    assert subjects.count(ourside.FAILING_SUBJECT) == 4


async def test_3a_3_ourside_each_email_sent_writes_one_platform_audit_row(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    before = owner_sql("SELECT count(*) FROM audit_log WHERE action = 'ourside.alert'")[0][0]
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    await ourside.run(at(15))
    await ourside.run(at(30))
    rows = owner_sql(
        "SELECT tenant_id, actor_type, target_type, after FROM audit_log "
        "WHERE action = 'ourside.alert' ORDER BY id"
    )[before:]
    [(tenant, actor, target, after)] = rows
    assert (tenant, actor, target) == (None, "system", "ourside_incident")
    assert after["stage"] == "failing"
    assert (after["recipients"], after["sent"], after["code"]) == (2, 2, "ExpiredToken")
    assert "@" not in str(after)


async def test_3a_3_ourside_staff_email_lines_are_kept_90_days(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """Review N3: a staff email line (it holds a staff address) is deleted 90 days after it
    was claimed, by the sweep; newer ones stay."""
    assert timedelta(days=90) == ourside.LINES_KEEP
    line = (
        "INSERT INTO staff_notification (id, dedupe_key, recipient, subject, status, created_at) "
        "VALUES (%s, %s, 'ops-a@cloudoptics.example', 'x', 'sent', %s)"
    )
    owner_sql(line, uuid.uuid4(), "ourside:old:failing", at(0) - timedelta(days=90, seconds=1))
    owner_sql(line, uuid.uuid4(), "ourside:kept:failing", at(0) - timedelta(days=89))
    use_broker()
    await ourside.run(at(0))
    assert owner_sql("SELECT dedupe_key FROM staff_notification") == [("ourside:kept:failing",)]


# --- the sweep's own record, the switch and start-up (review B2, S2, N4) -------------------------


async def test_3a_3_ourside_each_sweep_records_when_it_finished(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    """Review B2: each sweep's end is in ``ourside_sweep`` (its time, what its own call got,
    and what it sent), so RB-34's A4 can say whether the sweep has run lately. Off, nothing."""
    use_broker()
    before = owner_sql("SELECT clock_timestamp()")[0][0]
    await ourside.run(at(0))
    after = owner_sql("SELECT clock_timestamp()")[0][0]
    [(finished, probe, status, sent)] = owner_sql(
        "SELECT finished_at, probe, status, sent FROM ourside_sweep"
    )
    assert before <= finished <= after
    assert (probe, status, sent) == ("ok", "quiet", 0)
    use_broker("broker", EXPIRED)
    await ourside.run(at(15))
    await ourside.run(at(30))
    assert owner_sql("SELECT probe, status, sent FROM ourside_sweep ORDER BY finished_at") == [
        ("ok", "quiet", 0),
        ("refused", "quiet", 0),
        ("refused", "sent", 2),
    ]
    monkeypatch.setattr(staff, "ourside_alerts", False)
    await ourside.run(at(45))
    assert owner_sql("SELECT count(*) FROM ourside_sweep") == [(3,)]


async def test_3a_3_ourside_off_reads_calls_and_sends_nothing(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    monkeypatch.setattr(staff, "ourside_alerts", False)
    use_broker("broker", EXPIRED)
    Broken.identities = 0

    def no_database() -> None:
        raise AssertionError("the switch is off: the job must not open a session")

    monkeypatch.setattr(ourside, "get_sessionmaker", no_database)
    assert (await ourside.run(at(0))).status == "off"
    assert (await ourside.run(at(15))).status == "off"
    # The checks record nothing either.
    await ourside.note(EXPIRED)
    assert Broken.identities == 0 and outbox.sent == []


def test_3a_3_ourside_on_by_default_only_in_staging_and_production() -> None:
    """Review N4: on where it is deployed (its environment turns it on; no GitHub variable),
    off in development and CI unless set, so a developer's or CI's AWS chain is never swept."""
    assert Settings.model_fields["ourside_alerts"].default is False
    for env in ("local", "test", "demo"):
        assert Settings(environment=env).ourside_alerts is False, env  # type: ignore[arg-type]
    assert Settings(environment="local", ourside_alerts=True).ourside_alerts is True
    for env in ("staging", "production"):
        assert deployed(env, platform_admin_emails="ops@cloudoptics.example").ourside_alerts
        assert deployed(env, ourside_alerts="false").ourside_alerts is False


def test_3a_3_ourside_production_will_not_start_with_no_staff_address(  # type: ignore[no-untyped-def]
    caplog,
) -> None:
    """Review S2: in production, with the alert on, the API and the worker refuse to start
    without a staff address (setting names only); Production setup's first step asks for it
    (test_provision). Staging may still run without one: it logs a warning at start-up, and
    each incident records that no one was emailed."""
    with pytest.raises(RuntimeError) as refused:
        deployed("production", platform_admin_emails="").require_aws_connection_settings()
    assert str(refused.value) == (
        "refusing to start in production: CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set (the AWS "
        "access alert emails staff there, docs/11g RB-34)"
    )
    deployed("production", platform_admin_emails="ops@x.example").require_aws_connection_settings()
    deployed(
        "production", platform_admin_emails="", ourside_alerts="false"
    ).require_aws_connection_settings()
    caplog.set_level(logging.WARNING, logger="cloudoptics.platform.settings")
    deployed("staging", platform_admin_emails="").require_aws_connection_settings()
    assert (
        "CLOUDOPTICS_PLATFORM_ADMIN_EMAILS is not set: the AWS access alert emails no one "
        "(docs/11g RB-34)" in caplog.text
    )


def test_3a_3_ourside_no_deployment_switches_it_off() -> None:
    """On wherever the worker is deployed: each App Platform spec names its environment
    (staging, production), which turns the alert on, and neither sets the switch."""
    for env, spec in SPECS.items():
        found = spec.read_text(encoding="utf-8")
        assert f"key: CLOUDOPTICS_ENVIRONMENT, value: {env} " in found, spec.name
        assert "CLOUDOPTICS_OURSIDE_ALERTS" not in found, spec.name
        assert yaml.safe_load(found)


def test_3a_3_ourside_job_runs_every_15_minutes_one_at_a_time(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform import jobs

    job_app = jobs.get_job_app()
    [task] = [t for n, t in job_app.tasks.items() if n.endswith("connectors:ourside.sweep")]
    assert (task.queue, task.queueing_lock, task.lock) == (
        "notifications",
        "ourside.sweep",
        "ourside.sweep",
    )
    [periodic] = [
        p for p in job_app.periodic_registry.periodic_tasks.values() if p.task.name == task.name
    ]
    assert periodic.cron == "*/15 * * * *"
    start = datetime(2027, 1, 11, 7, 1, tzinfo=UTC).timestamp()
    first = periodic.croniter.get_next(ret_type=float, start_time=start)
    second = periodic.croniter.get_next(ret_type=float, start_time=first)
    assert second - first == 15 * 60
    # The sends stop in time for one more send (8 s) and the audit row.
    assert jobs.task_timeout("connectors:ourside.sweep") == 5 * 60
    assert jobs.task_timeout("connectors:ourside.sweep") >= ourside.SEND_BUDGET_S + 60


SHARED = {
    "ourside_signal": "DELETE,INSERT,SELECT",
    "ourside_incident": "INSERT,SELECT,UPDATE",
    "staff_notification": "DELETE,INSERT,SELECT,UPDATE",
    "ourside_sweep": "DELETE,INSERT,SELECT",
}


def tables(conn: psycopg.Connection) -> tuple[object, ...]:
    out = []
    for table in SHARED:
        row = conn.execute(
            "SELECT to_regclass(%s)::text, "
            "(SELECT relrowsecurity FROM pg_class WHERE relname = %s), "
            "(SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
            " FROM information_schema.role_table_grants "
            " WHERE table_name = %s AND grantee = 'cloudoptics_app'), "
            "(SELECT count(*) FROM information_schema.columns "
            " WHERE table_name = %s AND column_name = 'tenant_id')",
            (f"public.{table}", table, table, table),
        ).fetchone()
        assert row is not None
        out.append(tuple(row))
    version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert version is not None
    return (*out, version[0])


def test_3a_3_ourside_0097_round_trip_as_a_plain_owner() -> None:
    """Four shared tables with no workspace column, the app role's grants only (no DELETE of
    an incident), on and off as the plain owner; one head. The revision it follows is read from
    the migration, so re-pointing it after another merge needs no edit here."""
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision("0097")
    assert revision is not None
    previous = revision.down_revision
    assert isinstance(previous, str), previous
    with plain_owner(previous) as (cfg, name):
        command.upgrade(cfg, "0097")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            up = tables(conn)
            assert up == (
                *((f"{t}", False, grants, 0) for t, grants in SHARED.items()),
                "0097",
            )
            # At most one open incident.
            insert = (
                "INSERT INTO ourside_incident (id, started_at, opened_at, kind, hop, code) "
                "VALUES (%s, now(), now(), 'no_answer', 'get_caller_identity', 'HTTP 503')"
            )
            conn.execute(insert, (uuid.uuid4(),))
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (uuid.uuid4(),))
            signal_row = (
                "INSERT INTO ourside_signal (id, source, outcome, kind, hop, code, job_id) "
                "VALUES (%s, %s, %s, %s, 'x', %s, %s)"
            )
            for bad in (
                ("check", "refused", None, "y", None),  # a refusal carries its kind
                ("sweep", "ok", "roles_anywhere", None, None),  # a working call carries none
                ("sweep", "ok", None, "y", None),  # nor a code
                ("sweep", "no_answer", None, None, None),  # no answer carries its code
                ("check", "ok", None, None, None),  # only the sweep's call can work
                ("sweep", "refused", "roles_anywhere", "y", 7),  # a job is a check's
            ):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(signal_row, (uuid.uuid4(), *bad))
            conn.execute(signal_row, (uuid.uuid4(), "check", "no_answer", None, "y", 7))
            conn.execute("DELETE FROM ourside_incident")
            conn.execute("DELETE FROM ourside_signal")
            command.downgrade(cfg, previous)
            assert tables(conn) == (*((None, None, None, 0) for _ in SHARED), previous)
            command.upgrade(cfg, "0097")
            assert tables(conn) == up
