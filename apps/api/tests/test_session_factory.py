"""Role chaining: process credentials -> Cloudoptics broker role -> customer role."""

import logging
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from fake_aws import client_error

from cloudoptics.connectors import aws
from cloudoptics.connectors.aws import CHECK_CONFIG, SessionFactory
from cloudoptics.inventory import scanner

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)


class FakeSts:
    def __init__(self, owner: str, log: list[tuple[str, str, str | None]]) -> None:
        self.owner, self.log = owner, log

    def assume_role(self, **kw: Any) -> dict[str, Any]:
        self.log.append((self.owner, kw["RoleArn"], kw.get("ExternalId")))
        name = kw["RoleArn"].rsplit("/", 1)[-1]
        return {
            "Credentials": {
                "AccessKeyId": f"key-{name}",
                "SecretAccessKey": "s",
                "SessionToken": "t",
                "Expiration": NOW + timedelta(hours=1),
            }
        }


class FakeSession:
    log: ClassVar[list[tuple[str, str, str | None]]] = []
    configs: ClassVar[list[tuple[str, Any]]] = []  # (whose STS client, its botocore Config)

    def __init__(self, aws_access_key_id: str = "process", **_: Any) -> None:
        self.key = aws_access_key_id

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> FakeSts:
        assert service == "sts"
        self.configs.append((self.key, config))
        return FakeSts(self.key, self.log)


BROKER = "arn:aws:iam::111111111111:role/CloudopticsBroker"
CUSTOMER = "arn:aws:iam::222222222222:role/CloudopticsBillingReadOnly"


def test_without_broker_the_process_assumes_the_customer_role() -> None:
    FakeSession.log = []
    session = SessionFactory(make_session=FakeSession).assume(CUSTOMER, "ext", "n")
    assert FakeSession.log == [("process", CUSTOMER, "ext")]
    assert session.session.key == "key-CloudopticsBillingReadOnly"


def test_3a_3_a_bounded_assume_role_gives_its_config_to_the_sts_client() -> None:
    """The scan check passes ``CHECK_CONFIG`` (ADR-029 §8); jobs pass none and keep botocore's
    defaults."""
    FakeSession.configs = []
    factory = SessionFactory(make_session=FakeSession)
    factory.assume(CUSTOMER, "ext", "n", config=CHECK_CONFIG)
    factory.assume(CUSTOMER, "ext", "n")
    assert FakeSession.configs == [("process", CHECK_CONFIG), ("process", None)]


def test_with_broker_the_broker_assumes_the_customer_role_and_is_reused() -> None:
    FakeSession.log = []
    now = [NOW]
    factory = SessionFactory(broker_role_arn=BROKER, make_session=FakeSession, clock=lambda: now[0])
    factory.assume(CUSTOMER, "ext-1", "a")
    factory.assume(CUSTOMER, "ext-2", "b")
    assert FakeSession.log == [
        ("process", BROKER, None),
        ("key-CloudopticsBroker", CUSTOMER, "ext-1"),
        ("key-CloudopticsBroker", CUSTOMER, "ext-2"),
    ]
    now[0] = NOW + timedelta(minutes=56)  # inside the 5-minute refresh window
    factory.assume(CUSTOMER, "ext-3", "c")
    assert FakeSession.log[-2:] == [
        ("process", BROKER, None),
        ("key-CloudopticsBroker", CUSTOMER, "ext-3"),
    ]


class FakeRolesAnywhere:
    """Hands out broker credentials valid for one hour from the clock's current time."""

    role_arn = BROKER

    def __init__(self, now: list[datetime]) -> None:
        self.now, self.calls = now, 0

    def fetch(self) -> dict[str, Any]:
        self.calls += 1
        return {
            "AccessKeyId": f"ra-{self.calls}",
            "SecretAccessKey": "s",
            "SessionToken": "t",
            "Expiration": self.now[0] + timedelta(hours=1),
        }


def test_roles_anywhere_credentials_are_the_broker_and_refresh_before_expiry() -> None:
    FakeSession.log = []
    now = [NOW]
    ra = FakeRolesAnywhere(now)
    factory = SessionFactory(
        broker_role_arn=BROKER, make_session=FakeSession, clock=lambda: now[0], credentials=ra
    )
    factory.assume(CUSTOMER, "ext-1", "a")
    factory.assume(CUSTOMER, "ext-2", "b")
    # Roles Anywhere already gives the broker role: no second AssumeRole, one CreateSession.
    assert FakeSession.log == [("ra-1", CUSTOMER, "ext-1"), ("ra-1", CUSTOMER, "ext-2")]
    assert ra.calls == 1
    now[0] = NOW + timedelta(minutes=54)
    factory.assume(CUSTOMER, "ext-3", "c")
    assert ra.calls == 1
    now[0] = NOW + timedelta(minutes=55, seconds=1)  # inside the 5-minute window
    factory.assume(CUSTOMER, "ext-4", "d")
    assert ra.calls == 2
    assert FakeSession.log[-1] == ("ra-2", CUSTOMER, "ext-4")


def test_roles_anywhere_into_a_different_role_chains_to_the_broker() -> None:
    FakeSession.log = []
    now = [NOW]
    ra = FakeRolesAnywhere(now)
    ra.role_arn = "arn:aws:iam::111111111111:role/CloudopticsWorkload"
    factory = SessionFactory(
        broker_role_arn=BROKER, make_session=FakeSession, clock=lambda: now[0], credentials=ra
    )
    factory.assume(CUSTOMER, "ext", "a")
    assert FakeSession.log == [("ra-1", BROKER, None), ("key-CloudopticsBroker", CUSTOMER, "ext")]


def test_the_broker_client_is_rebuilt_only_when_the_session_is_renewed() -> None:
    now = [NOW]
    built: list[tuple[str, str]] = []

    class Session(FakeSession):
        def client(self, service: str, region_name: str | None = None, **_: Any) -> Any:
            built.append((self.key, service))
            return (self.key, service)

    ra = FakeRolesAnywhere(now)
    factory = SessionFactory(make_session=Session, clock=lambda: now[0], credentials=ra)
    assert factory.broker_client("kms", "eu-west-2") == ("ra-1", "kms")
    assert factory.broker_client("kms", "eu-west-2") == ("ra-1", "kms")
    assert built == [("ra-1", "kms")]
    now[0] = NOW + timedelta(minutes=58)
    assert factory.broker_client("kms", "eu-west-2") == ("ra-2", "kms")
    assert factory.broker_session().key == "ra-2"


def test_roles_anywhere_is_built_from_settings(monkeypatch: Any) -> None:
    from pydantic import SecretStr

    from cloudoptics.connectors import rolesanywhere, service
    from cloudoptics.platform.settings import Settings

    made: dict[str, Any] = {}

    class Creds:
        role_arn = BROKER

        def __init__(self, **kw: Any) -> None:
            made.update(kw)

    settings = Settings(
        broker_credentials="auto",
        roles_anywhere_certificate="CERT",
        roles_anywhere_private_key=SecretStr("KEY"),
        roles_anywhere_trust_anchor_arn="arn:aws:rolesanywhere:eu-west-2:1:trust-anchor/a",
        roles_anywhere_profile_arn="arn:aws:rolesanywhere:eu-west-2:1:profile/p",
        roles_anywhere_role_arn=BROKER,
        aws_broker_role_arn=BROKER,
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(rolesanywhere, "RolesAnywhereCredentials", Creds)
    monkeypatch.setattr(service, "_session_factory", None)
    factory = service.get_session_factory()
    assert made["private_key"] == "KEY" and made["role_arn"] == BROKER
    assert factory._broker_role_arn is None  # no chaining into the same role
    monkeypatch.setattr(service, "_session_factory", None)


class StallingSession(FakeSession):
    """The process identity's STS stops in the broker's renewal while ``stall`` is set, until
    ``go``; the configs its STS clients were built with are recorded."""

    stall = threading.Event()
    go = threading.Event()
    stalled = threading.Event()

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
        sts = super().client(service, region_name, config)
        if self.key != "process" or not self.stall.is_set():
            return sts
        cls = type(self)

        class Stalls:
            def assume_role(self, **kw: Any) -> dict[str, Any]:
                cls.stalled.set()
                assert cls.go.wait(10), "the test never let the renewal go"
                return sts.assume_role(**kw)

        return Stalls()


@pytest.fixture
def stalling() -> Any:
    FakeSession.log, FakeSession.configs = [], []
    for flag in (StallingSession.stall, StallingSession.go, StallingSession.stalled):
        flag.clear()
    yield StallingSession
    StallingSession.go.set()


@pytest.mark.timing
def test_3a_3_a_stalled_broker_renewal_holds_no_other_caller_up(stalling: Any) -> None:
    """The broker's renewal is a network call made without the factory's lock: while one
    caller renews (here stalled), the others keep using the current broker credentials, which
    are still valid for five minutes. The renewal's STS client is bounded (``CHECK_CONFIG``)."""
    now = [NOW]
    factory = SessionFactory(broker_role_arn=BROKER, make_session=stalling, clock=lambda: now[0])
    factory.assume(CUSTOMER, "ext-1", "a")
    now[0] = NOW + timedelta(minutes=56)  # renewal due, the current credentials still valid
    stalling.stall.set()
    renewer = threading.Thread(target=factory.assume, args=(CUSTOMER, "ext-2", "b"))
    renewer.start()
    assert stalling.stalled.wait(5), "no renewal was started"
    started = time.monotonic()
    other = factory.assume(CUSTOMER, "ext-3", "c")
    assert time.monotonic() - started < 1
    assert other.session.key == "key-CloudopticsBillingReadOnly"
    assert FakeSession.log[-1] == ("key-CloudopticsBroker", CUSTOMER, "ext-3")
    stalling.go.set()
    renewer.join(5)
    assert not renewer.is_alive()
    broker_sts = [c for who, c in FakeSession.configs if who == "process"]
    assert broker_sts == [CHECK_CONFIG, CHECK_CONFIG]


@pytest.mark.timing
def test_3a_3_with_no_usable_broker_credentials_a_caller_waits_a_bounded_time(
    stalling: Any, monkeypatch: Any
) -> None:
    """With no broker credentials to use meanwhile (the first renewal, or expired ones), a
    caller waits for the renewal in progress at most ``RENEW_WAIT_S``, then fails with a
    timeout, which the scan check answers as no answer: it is never held until AWS answers."""
    monkeypatch.setattr(aws, "RENEW_WAIT_S", 0.3)
    factory = SessionFactory(broker_role_arn=BROKER, make_session=stalling, clock=lambda: NOW)
    stalling.stall.set()
    renewer = threading.Thread(target=factory.assume, args=(CUSTOMER, "ext-1", "a"))
    renewer.start()
    assert stalling.stalled.wait(5), "no renewal was started"
    started = time.monotonic()
    with pytest.raises(aws.RenewalInProgress):  # a TimeoutError, about us (#272 review N12)
        factory.assume(CUSTOMER, "ext-2", "b")
    assert time.monotonic() - started < 2
    stalling.go.set()
    renewer.join(5)
    assert factory.assume(CUSTOMER, "ext-3", "c").session.key == "key-CloudopticsBillingReadOnly"


class RefusingSession(FakeSession):
    """The process identity's AssumeRole of the broker role is refused (AccessDenied: say an
    IAM change on Cloudoptics' side) while ``refuse`` is set; with ``meet``, only once another
    caller has arrived too."""

    refuse = threading.Event()
    meet: ClassVar[threading.Barrier | None] = None

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
        sts = super().client(service, region_name, config)
        if self.key != "process" or not self.refuse.is_set():
            return sts
        cls = type(self)

        class No:
            def assume_role(self, **_: Any) -> Any:
                meet, cls.meet = cls.meet, None  # only the first refusal waits
                if meet is not None:
                    meet.wait()
                raise client_error("AccessDenied", "AssumeRole")

        return No()


@pytest.fixture
def refusing() -> Any:
    FakeSession.log, FakeSession.configs = [], []
    RefusingSession.refuse.clear()
    RefusingSession.meet = None
    yield RefusingSession
    RefusingSession.refuse.clear()
    RefusingSession.meet = None


def test_3a_3_a_refused_renewal_keeps_using_the_current_credentials(
    refusing: Any, caplog: Any
) -> None:
    """AWS refusing the broker's renewal says nothing about a customer's role: while the
    current broker credentials are still valid, the renewer uses them as every other caller
    does, logs the refusal by its type, and both accounts get their real answer (before, the
    renewer's account showed the refusal as "no access")."""
    caplog.set_level(logging.WARNING, logger="cloudoptics.connectors.aws")
    now = [NOW]
    factory = SessionFactory(broker_role_arn=BROKER, make_session=refusing, clock=lambda: now[0])
    factory.assume(CUSTOMER, "ext-0", "a")
    now[0] = NOW + timedelta(minutes=56)  # renewal due, current credentials valid 4 more minutes
    meet = refusing.meet = threading.Barrier(2, timeout=5)
    refusing.refuse.set()
    results: dict[str, Any] = {}

    def check(account: str, first: bool) -> None:
        if not first:
            meet.wait()  # the renewer is in STS now
        try:
            results[account] = scanner.check_access(factory, account, "ext", uuid.uuid4())
        except Exception as exc:  # the test reports it
            results[account] = f"raised {type(exc).__name__}"

    threads = [
        threading.Thread(target=check, args=("111122223333", True)),
        threading.Thread(target=check, args=("444455556666", False)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == {"111122223333": None, "444455556666": None}
    said = [r.getMessage() for r in caplog.records if r.name == "cloudoptics.connectors.aws"]
    # AWS's code only, never the exception's message. The other caller may find the renewal
    # over and try again itself (refused too): one line, or two alike.
    line = "broker credentials not renewed, the current ones are used until they expire: "
    assert said and set(said) == {line + "AccessDenied"}, said


def test_3a_3_a_refused_renewal_with_nothing_usable_is_no_answer(refusing: Any) -> None:
    """Renewal refused once the current broker credentials have expired: nothing can be
    checked, and the scan check counts the account as unchecked (its stored access kept),
    never as "no access". The error keeps AWS's code."""
    now = [NOW]
    factory = SessionFactory(broker_role_arn=BROKER, make_session=refusing, clock=lambda: now[0])
    factory.assume(CUSTOMER, "ext-0", "a")
    now[0] = NOW + timedelta(hours=1, minutes=1)  # expired, and renewal keeps failing
    refusing.refuse.set()
    for _ in range(2):
        with pytest.raises(ClientError) as raised:
            scanner.check_access(factory, "111122223333", "ext", uuid.uuid4())
        assert isinstance(raised.value, aws.BrokerRenewalError)
        assert raised.value.response["Error"]["Code"] == "AccessDenied"


def test_3a_3_a_refusal_that_outlasts_the_current_credentials_hands_back_nothing(
    refusing: Any,
) -> None:
    """The renewer read the current broker credentials while they had one second left, and
    STS took 10 s to refuse (``CHECK_CONFIG`` allows about 12). By then they have expired, so
    the renewer is not handed them: the refusal is raised as ``BrokerRenewalError`` (no
    answer, AWS's code kept), never credentials past their expiry (#221 review)."""
    now = [NOW]
    factory = SessionFactory(broker_role_arn=BROKER, make_session=refusing, clock=lambda: now[0])
    factory.assume(CUSTOMER, "ext-0", "a")
    expires = factory._broker.expires
    assert expires is not None
    now[0] = expires - timedelta(seconds=1)

    class Slow(RefusingSession):
        def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
            inner = super().client(service, region_name, config)
            if self.key != "process":
                return inner

            class Late:
                def assume_role(self, **kw: Any) -> Any:
                    now[0] += timedelta(seconds=10)  # STS answers 10 s later
                    return inner.assume_role(**kw)

            return Late()

    factory._base = Slow()
    refusing.refuse.set()
    with pytest.raises(aws.BrokerRenewalError) as raised:
        factory.broker_session()
    assert raised.value.response["Error"]["Code"] == "AccessDenied"
    assert now[0] > expires


class StallsThenFails(FakeSession):
    """The process identity's AssumeRole of the broker role stops until ``go``, then fails
    with ``error``."""

    error: ClassVar[BaseException | None] = None
    stalled = threading.Event()
    go = threading.Event()
    calls: ClassVar[int] = 0

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> Any:
        sts = super().client(service, region_name, config)
        if self.key != "process":
            return sts
        cls = type(self)

        class Fails:
            def assume_role(self, **_: Any) -> Any:
                cls.calls += 1
                cls.stalled.set()
                assert cls.go.wait(10), "the test never let the renewal go"
                assert cls.error is not None
                raise cls.error

        return Fails()


@pytest.mark.timing
@pytest.mark.parametrize(
    "error",
    [client_error("InvalidClientTokenId", "AssumeRole"), NoCredentialsError()],
    ids=["refused", "no_credentials"],
)
def test_3a_3_a_caller_that_waited_on_a_failed_renewal_gets_its_failure(
    error: BaseException,
) -> None:
    """#272 review S5 (R11): with nothing usable, a caller waits for the renewal in progress.
    When that renewal fails, the caller gets the same failure (AWS's refusal as
    ``BrokerRenewalError`` with its code; any other error of the same type), its own object,
    not a timeout: a refusal of our key reads as a refusal whoever asked first."""
    FakeSession.log, FakeSession.configs = [], []
    StallsThenFails.error, StallsThenFails.calls = error, 0
    StallsThenFails.stalled.clear()
    StallsThenFails.go.clear()
    factory = SessionFactory(
        broker_role_arn=BROKER, make_session=StallsThenFails, clock=lambda: NOW
    )
    got: dict[str, BaseException] = {}

    def call(who: str) -> None:
        try:
            factory.broker_session()
        except Exception as exc:  # the test reports it
            got[who] = exc

    renewer = threading.Thread(target=call, args=("renewer",))
    renewer.start()
    assert StallsThenFails.stalled.wait(5), "no renewal was started"
    waiter = threading.Thread(target=call, args=("waiter",))
    waiter.start()
    time.sleep(0.2)  # the waiter is waiting on the renewal
    StallsThenFails.go.set()
    for thread in (renewer, waiter):
        thread.join(5)
    assert StallsThenFails.calls == 1  # the waiter did not renew: it got the renewer's answer
    assert type(got["waiter"]) is type(got["renewer"])
    assert got["waiter"] is not got["renewer"]
    if isinstance(error, ClientError):
        assert isinstance(got["waiter"], aws.BrokerRenewalError)
        assert got["waiter"].response["Error"]["Code"] == "InvalidClientTokenId"
    else:
        assert type(got["waiter"]) is NoCredentialsError


def test_3a_3_renewal_failures_come_with_their_age_and_can_be_given_back() -> None:
    """The staff alert takes the renewals refused while the current credentials worked, with how
    long ago each failed (#272 review N9), and gives them back when it could not record them
    (N8): they come again, oldest first, before newer ones, at most the newest
    ``RENEWAL_FAILURES_KEPT``."""
    now = [NOW]
    factory = SessionFactory(broker_role_arn=BROKER, make_session=FakeSession, clock=lambda: now[0])
    for minute in (0, 1, 2):
        now[0] = NOW + timedelta(minutes=minute)
        factory._failed_renewal(factory._broker, RuntimeError(str(minute)))
    now[0] = NOW + timedelta(minutes=5)
    taken = factory.renewal_failures()
    assert [age for _, age in taken] == [timedelta(minutes=m) for m in (5, 4, 3)]
    assert factory.renewal_failures() == []
    now[0] = NOW + timedelta(minutes=6)
    factory._failed_renewal(factory._broker, RuntimeError("6"))
    factory.give_back_renewal_failures([failure for failure, _ in taken])
    again = factory.renewal_failures()
    assert [str(failure.error) for failure, _ in again] == ["0", "1", "2", "6"]
    assert [age for _, age in again] == [timedelta(minutes=m) for m in (6, 5, 4, 0)]
    many = [
        aws.RenewalFailure(NOW, "broker_role", RuntimeError(str(n)))
        for n in range(aws.RENEWAL_FAILURES_KEPT + 5)
    ]
    factory.give_back_renewal_failures(many)
    kept = [str(failure.error) for failure, _ in factory.renewal_failures()]
    assert kept == [str(n) for n in range(5, aws.RENEWAL_FAILURES_KEPT + 5)]


@pytest.mark.parametrize(
    "code",
    [
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidClientTokenId",
        "UnrecognizedClientException",
        "RequestExpired",
        "IncompleteSignature",
        "MissingAuthenticationToken",
        "OptInRequired",
        # Our signature, not the customer's role (IAM, "Troubleshoot Signature Version 4
        # signing"; #272 review S4).
        "SignatureDoesNotMatch",
    ],
)
def test_3a_3_aws_refusing_our_credentials_is_no_answer(code: str) -> None:
    """A customer's AssumeRole answered with a code about the caller's own credentials (STS
    common error types; botocore's ``INVALID_CREDENTIAL_ERROR_CODES``) says nothing about the
    customer's role: no answer, never "no access". AccessDenied stays "no access"."""

    class Answers:
        def assume(self, *_: Any, **__: Any) -> Any:
            raise client_error(answer, "AssumeRole")

    answer = code
    with pytest.raises(ClientError):
        scanner.check_access(Answers(), "111122223333", "ext", uuid.uuid4())
    answer = "AccessDenied"
    assert scanner.check_access(Answers(), "111122223333", "ext", uuid.uuid4()) == "AccessDenied"


class OneAtATime(FakeSession):
    """Counts the clients made from a session and any two made at the same moment."""

    guard = threading.Lock()
    inside = 0
    made: ClassVar[list[str]] = []
    overlaps = 0

    def client(self, service: str, region_name: str | None = None, config: Any = None) -> FakeSts:
        cls = OneAtATime
        with cls.guard:
            cls.inside += 1
            cls.made.append(self.key)
            cls.overlaps += cls.inside > 1
        time.sleep(0.05)
        with cls.guard:
            cls.inside -= 1
        return super().client(service, region_name, config)


@pytest.mark.parametrize("broker", [None, BROKER])
def test_3a_3_threads_assuming_at_once_share_one_sts_client_never_the_session(
    broker: str | None,
) -> None:
    """The scan check assumes its accounts' roles in parallel threads (3a-HOLD-2). boto3's
    sessions are not thread-safe and its clients are ("Session objects are not thread safe
    and should not be shared across threads and processes"; "Unlike Resources and Sessions,
    clients are generally thread-safe", boto3 1.45.8 guides, read 25 Dec 2026): the shared
    session makes one STS client per Config, under the factory's lock, and every thread uses
    that client; each customer role gets its own session."""
    FakeSession.log = []
    OneAtATime.made, OneAtATime.overlaps = [], 0
    factory = SessionFactory(
        broker_role_arn=broker or "", make_session=OneAtATime, clock=lambda: NOW
    )
    start = threading.Barrier(8, timeout=5)
    got: list[Any] = []

    def one(n: int) -> None:
        start.wait()
        got.append(factory.assume(CUSTOMER, f"ext-{n}", "n", config=CHECK_CONFIG).session)

    threads = [threading.Thread(target=one, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(e for _, role, e in FakeSession.log if role == CUSTOMER) == [
        f"ext-{n}" for n in range(8)
    ]
    source = "key-CloudopticsBroker" if broker else "process"
    assert OneAtATime.made.count(source) == 1
    assert OneAtATime.overlaps == 0
    assert len({id(s) for s in got}) == 8
