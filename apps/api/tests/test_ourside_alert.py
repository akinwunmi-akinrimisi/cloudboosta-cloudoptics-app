"""Staff are emailed when our own AWS access fails (OURSIDE-ALERT; docs/11g RB-34, ADR-029 §8).

Since 3a-HOLD-3 a fault on our side decides nothing about any customer; this alert is how staff
hear of it. The checks run as on staging: the 6-hourly ``connection.check`` jobs are queued and
run by a Procrastinate worker over the real ``SessionFactory``, whose STS (``Broken``) refuses
what AWS would refuse; ``ourside.run`` is the 15-minute job's body, given the time it runs at.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import psycopg
import pytest
import yaml
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from botocore.exceptions import ClientError, EndpointConnectionError
from conftest import ADMIN_URL, API_DIR, _with_db
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import AsyncClient
from test_drift_migration import plain_owner
from test_our_side_faults import STATE, healthy_connection, history, sts_error
from test_session_factory import BROKER, NOW, FakeSession

from cloudoptics.connectors import ourside, service
from cloudoptics.connectors.aws import BrokerRenewalError, SessionFactory
from cloudoptics.connectors.rolesanywhere import RolesAnywhereCredentials, RolesAnywhereError
from cloudoptics.connectors.validation import CouldNotCheck
from cloudoptics.notifications.email import Email, EmailError, set_mailer
from cloudoptics.platform.settings import Settings, get_settings

REPO = Path(__file__).resolve().parents[3]
SPECS = [REPO / "infra" / "digitalocean" / n for n in ("app.yaml", "app.production.yaml")]
STAFF = ("ops-a@cloudoptics.example", "ops-b@cloudoptics.example")
TABLES = ("staff_notification", "ourside_incident", "ourside_signal")
EXPIRED = sts_error("ExpiredToken", 400)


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
    """The alert on (its default), every staff address its recipient, nothing left from
    another test, the AWS session factory put back afterwards, and the test's clock (``at``)
    started at the database's time, which the refusals the checks record carry."""
    global START
    START = owner_sql("SELECT now()")[0][0].astimezone(UTC)
    settings = get_settings()
    monkeypatch.setattr(settings, "ourside_alerts", True)
    monkeypatch.setattr(settings, "ourside_alert_emails", "")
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


# --- the real job path ------------------------------------------------------------------------


async def test_3a_3_ourside_broker_refused_across_two_workspaces_emails_staff_once_per_incident(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings, caplog
) -> None:
    """Our broker's session expired: both workspaces' checks are refused with ExpiredToken.
    One email per staff address once it has lasted 10 minutes, none on the next run; one
    "working again" email each when our credentials work again; a new failure is a new
    incident. No email names a workspace, and no customer gets one."""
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
        owner_sql("SELECT outcome, kind, hop, code FROM ourside_signal ORDER BY at")
        == [("refused", "broker_credentials", "assume_role", "ExpiredToken")] * 2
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
        "our broker credentials were refused (ExpiredToken at get_caller_identity)",
        "ExpiredToken at assume_role: 2",
        "ExpiredToken at get_caller_identity: 2",
        "Workspaces with a connection check that failed since then: 2",
        "Credentials in use: iam-user (access key)",
        "docs/11g RB-34",
    ):
        assert part in email.text, part
    since = owner_sql("SELECT min(at) FROM ourside_signal")[0][0]
    assert f"Since: {since.astimezone(UTC):%Y-%m-%d %H:%M} UTC" in email.text
    for body in (email.text, email.html):
        for secret in (t1, t2, c1, c2, *accounts, "arn:", "111111111111", "oa-"):
            assert str(secret) not in body
    assert "@" not in caplog.text.replace("@example.com", "")  # no staff address logged

    # The next run: still failing, nothing more.
    again = await ourside.run(at(31))
    assert (again.status, again.access, again.sent) == ("quiet", "failing", 0)
    assert len(outbox.sent) == 2

    # Fixed: the next check of our credentials works; one "working again" email each.
    use_broker()
    working = await ourside.run(at(46))
    assert (working.status, working.access, working.sent) == ("sent", "working", 2)
    assert incidents(owner_sql)[0][4] is True
    assert [m.subject for m in outbox.sent[2:]] == [ourside.WORKING_SUBJECT] * 2
    assert ourside.WORKING_SUBJECT == "Our own AWS access is working again (RB-34)"
    assert "Workspaces with a connection check that failed meanwhile: 2" in outbox.sent[2].text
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
    assert owner_sql("SELECT outcome FROM ourside_signal WHERE outcome = 'refused'") == []
    assert incidents(owner_sql) == [] and outbox.sent == []


async def test_3a_3_ourside_one_workspace_throttled_alerts_no_staff(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """One workspace's ThrottlingException is AWS saying "not now" to that check, never our
    credentials failing."""
    tenant, connection, _ = await healthy_connection(client, login, "oa-throttle@example.com")
    use_broker()
    Broken.customer = sts_error("ThrottlingException", 400)
    await run_checks((tenant, connection))
    for minutes in (1, 16, 31):
        assert (await ourside.run(at(minutes))).sent == 0
    assert owner_sql("SELECT count(*) FROM ourside_signal WHERE outcome = 'refused'") == [(0,)]
    assert incidents(owner_sql) == [] and outbox.sent == []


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
        trust_anchor_arn="arn:aws:rolesanywhere:eu-west-2:111111111111:trust-anchor/a",
        profile_arn="arn:aws:rolesanywhere:eu-west-2:111111111111:profile/p",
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


# --- the threshold ----------------------------------------------------------------------------


def signal(owner_sql, minutes: float, outcome: str = "refused", code: str = "ExpiredToken") -> None:  # type: ignore[no-untyped-def]
    """A signal ``minutes`` after the test's start, as the job or a check writes it."""
    refused = outcome == "refused"
    owner_sql(
        "INSERT INTO ourside_signal (id, at, outcome, kind, hop, code) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        uuid.uuid4(),
        at(minutes),
        outcome,
        "broker_credentials" if refused else None,
        "assume_role" if refused else "get_caller_identity",
        code if refused else None,
    )


async def test_3a_3_ourside_refused_for_10_minutes_with_no_success_between(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """The threshold: refusals since the last working check of our credentials, the first at
    least ``PERSIST`` (10 minutes) before the newest, and the newest at most ``FRESH`` (30
    minutes) old. Here the job's own check gets no answer, so only these rows decide."""
    use_broker("broker", EndpointConnectionError(endpoint_url="https://sts.amazonaws.com"))
    assert (timedelta(minutes=10), timedelta(minutes=30)) == (ourside.PERSIST, ourside.FRESH)

    # 9 minutes 59 seconds apart: not yet.
    signal(owner_sql, 0)
    signal(owner_sql, 10 - 1 / 60)
    assert (await ourside.run(at(10))).probe == "no_answer"
    assert incidents(owner_sql) == []
    # Exactly 10 minutes: now.
    signal(owner_sql, 10)
    assert (await ourside.run(at(10))).sent == 2
    assert len(incidents(owner_sql)) == 1
    clear(owner_sql)

    # A working check between two refusals starts the count again.
    signal(owner_sql, 0)
    signal(owner_sql, 5, "ok")
    signal(owner_sql, 12)
    assert (await ourside.run(at(12))).access == "unknown"
    assert incidents(owner_sql) == []
    signal(owner_sql, 22)
    assert (await ourside.run(at(22))).access == "failing"
    clear(owner_sql)

    # Old refusals only (the newest more than 30 minutes ago): not opened on stale evidence.
    signal(owner_sql, 0)
    signal(owner_sql, 15)
    assert (await ourside.run(at(45) + timedelta(seconds=1))).access == "unknown"
    assert incidents(owner_sql) == []
    assert (await ourside.run(at(45))).access == "failing"


async def test_3a_3_ourside_an_open_incident_ends_only_when_our_credentials_work(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    """No answer from AWS (unreachable) is not "working again": the incident stays open, and
    only a check of our credentials that works ends it."""
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    assert (await ourside.run(at(15))).access == "failing"
    use_broker("broker", EndpointConnectionError(endpoint_url="https://sts.amazonaws.com"))
    assert (await ourside.run(at(30))).access == "failing"
    assert [i[4] for i in incidents(owner_sql)] == [False]
    use_broker()
    assert (await ourside.run(at(45))).access == "working"
    assert [i[4] for i in incidents(owner_sql)] == [True]


#: (case, the failure, what it is classified as: kind, hop, code; None when not ours)
CLASSIFIED: list[tuple[str, BaseException, tuple[str, str, str] | None]] = [
    (
        "customer_assume_role_signed_with_expired_token",
        CouldNotCheck("assume_role", "ExpiredToken", ours="assume_role"),
        ("broker_credentials", "assume_role", "ExpiredToken"),
    ),
    (
        "broker_renewal_refused",
        CouldNotCheck("assume_role", "AccessDenied", ours="broker_role"),
        ("broker_credentials", "broker_role", "AccessDenied"),
    ),
    (
        "roles_anywhere_403",
        RolesAnywhereError("CreateSession failed: HTTP 403 x", code="HTTP 403"),
        ("roles_anywhere", "create_session", "HTTP 403"),
    ),
    (
        "renewal_raised_outside_validation",
        BrokerRenewalError(sts_error("InvalidClientTokenId", 403).response, "AssumeRole"),
        ("broker_credentials", "broker_role", "InvalidClientTokenId"),
    ),
    (
        "kms_decrypt_with_our_expired_token",
        ClientError({"Error": {"Code": "ExpiredTokenException", "Message": "x"}}, "Decrypt"),
        ("broker_credentials", "decrypt", "ExpiredTokenException"),
    ),
    ("customer_access_denied", CouldNotCheck("assume_role", "AccessDenied"), None),
    ("customer_role_refused_outright", sts_error("AccessDenied", 403), None),
    ("throttled", CouldNotCheck("assume_role", "ThrottlingException"), None),
    ("sts_unavailable", sts_error("ServiceUnavailable", 503), None),
    ("unreachable", EndpointConnectionError(endpoint_url="https://sts.amazonaws.com"), None),
    ("later_check_not_now", CouldNotCheck("cost_explorer", "Throttling"), None),
    ("anything_else", RuntimeError("boom"), None),
]


@pytest.mark.parametrize(("case", "error", "expected"), CLASSIFIED, ids=[c[0] for c in CLASSIFIED])
def test_3a_3_ourside_only_our_own_hop_is_ours(case: str, error: BaseException, expected) -> None:  # type: ignore[no-untyped-def]
    found = ourside.classify(error)
    assert (None if found is None else (found.kind, found.hop, found.code)) == expected, case


def test_3a_3_ourside_validation_marks_only_our_hop_as_ours() -> None:
    """``validation._answered`` at the AssumeRole: a refused renewal of the broker's own
    credentials is the broker role's hop, a code about the credentials that signed the
    customer's AssumeRole is that hop, and the customer's AccessDenied is no hop of ours."""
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
    assert getattr(raised(sts_error("Throttling", 400)), "ours", "") is None
    assert raised(sts_error("AccessDenied", 403)) is None  # an answer: the customer's
    # Made as the customer's role, a code about the caller's credentials is theirs (#236 N1).
    assert raised(sts_error("OptInRequired", 403), "cost_explorer") is None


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


async def test_3a_3_ourside_iam_user_has_no_certificate_to_warn_about(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings
) -> None:
    use_broker()
    assert get_settings().uses_roles_anywhere is False
    swept = await ourside.run(at(0))
    assert (swept.status, swept.credentials, swept.sent) == ("quiet", "iam-user", 0)


# --- recipients and the email-once rules -------------------------------------------------------


async def test_3a_3_ourside_no_recipient_sends_nothing_and_the_next_run_does(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(staff, "platform_admin_emails", " , ")
    use_broker("broker", EXPIRED)
    await ourside.run(at(0))
    caplog.set_level(logging.WARNING, logger="cloudoptics.connectors.ourside")
    swept = await ourside.run(at(15))
    assert (swept.status, swept.access, swept.sent) == ("no_recipient", "failing", 0)
    assert "our own AWS access alert (failing): no staff address to email" in caplog.text
    assert outbox.sent == [] and lines(owner_sql) == []
    # Its own list first, else every staff address.
    monkeypatch.setattr(staff, "ourside_alert_emails", " OPS-ONCALL@cloudoptics.example , ")
    assert staff.ourside_alert_recipients == {"ops-oncall@cloudoptics.example"}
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


# --- switch, schedule, migration --------------------------------------------------------------


async def test_3a_3_ourside_off_reads_calls_and_sends_nothing(  # type: ignore[no-untyped-def]
    owner_sql, outbox: Outbox, staff: Settings, monkeypatch
) -> None:
    assert Settings.model_fields["ourside_alerts"].default is True
    monkeypatch.setattr(staff, "ourside_alerts", False)
    use_broker("broker", EXPIRED)
    Broken.identities = 0

    def no_database() -> None:
        raise AssertionError("the switch is off: the job must not open a session")

    monkeypatch.setattr(ourside, "get_sessionmaker", no_database)
    assert (await ourside.run(at(0))).status == "off"
    assert (await ourside.run(at(15))).status == "off"
    assert Broken.identities == 0 and outbox.sent == []


def test_3a_3_ourside_no_deployment_switches_it_off() -> None:
    """On wherever the worker runs: neither App Platform spec sets the switch, so its default
    (on) applies."""
    for spec in SPECS:
        found = spec.read_text(encoding="utf-8")
        assert "CLOUDOPTICS_ENVIRONMENT" in found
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
    "staff_notification": "INSERT,SELECT,UPDATE",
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
    """Three shared tables with no workspace column, the app role's grants only (no DELETE of
    an incident or an email line), on and off as the plain owner; one head."""
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision("0097")
    assert revision is not None and revision.down_revision == "0085"
    with plain_owner("0085") as (cfg, name):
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
                "VALUES (%s, now(), now(), 'roles_anywhere', 'create_session', 'HTTP 403')"
            )
            conn.execute(insert, (uuid.uuid4(),))
            with pytest.raises(psycopg.errors.UniqueViolation):
                conn.execute(insert, (uuid.uuid4(),))
            # A refusal carries its kind and code; a working check carries neither.
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "INSERT INTO ourside_signal (id, outcome, hop) VALUES (%s, 'refused', 'x')",
                    (uuid.uuid4(),),
                )
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "INSERT INTO ourside_signal (id, outcome, kind, hop, code) "
                    "VALUES (%s, 'ok', 'roles_anywhere', 'x', 'y')",
                    (uuid.uuid4(),),
                )
            conn.execute("DELETE FROM ourside_incident")
            command.downgrade(cfg, "0085")
            assert tables(conn) == (*((None, None, None, 0) for _ in SHARED), "0085")
            command.upgrade(cfg, "0097")
            assert tables(conn) == up
