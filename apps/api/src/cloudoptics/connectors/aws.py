"""AWS connection helpers: External IDs, quick-create links and assumed-role sessions."""

from __future__ import annotations

import copy
import logging
import secrets
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import urlencode

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

STACK_REGION = "us-east-1"  # BCM Data Exports (CUR 2.0) is created in us-east-1
BILLING_ROLE_NAME = "CloudopticsBillingReadOnly"
RESOURCE_ROLE_NAME = "CloudopticsResourceReadOnly"
STACK_NAME = "cloudoptics-billing-access"
RESOURCE_STACK_NAME = "cloudoptics-resource-access"
STACKSET_STACK_NAME = "cloudoptics-resource-stackset"
# The single stack (infra/cloudformation/cloudoptics-access.yaml) that replaces the three above.
ACCESS_STACK_NAME = "cloudoptics-access"
ACCESS_TEMPLATE_VERSION = "2.4.0"
# 2.2.0 only adds the optional split cost data parameter to the export (founder Q5, 16 Dec 2026),
# and 2.3.0 only adds scaling reads to the optional map role (ADR-024 section 1): a stack on 2.1.0
# or later is told the update is optional, and what it is for.
OPTIONAL_UPDATE_FROM = "2.1.0"
SPLIT_TEMPLATE_VERSION = "2.2.0"
# What an optional update adds, said for the update the stack would actually get (review I3 of
# #164: the split note must not say "only" when the same update also changes the map role).
OPTIONAL_UPDATE_NOTE = (
    "This update is optional. It lets you add AWS split cost data (containers and NAT gateway "
    "traffic) to your bill export."
)
SCALING_UPDATE_NOTE = (
    "This update is optional. It lets the application map read how your servers, containers "
    "and functions scale, so Cloudoptics can suggest how to run them for less. It changes only "
    "the application map role."
)
SPLIT_AND_SCALING_UPDATE_NOTE = (
    "This update is optional. It lets you add AWS split cost data (containers and NAT gateway "
    "traffic) to your bill export, and lets the application map read how your servers, "
    "containers and functions scale. Its only permission change is to the application map role."
)
SCALING_TEMPLATE_VERSION = "2.3.0"  # scaling reads on the map role (ADR-024 section 1)
# 2.4.0 adds one read to the billing role, budgets:DescribeBudgetActionsForAccount, for the
# guardrail check (PRD v2 GRD AC2, ADR-026). Without it the check still reads budgets and alerts.
GUARDRAIL_TEMPLATE_VERSION = "2.4.0"
GUARDRAIL_UPDATE_NOTE = (
    "This update is optional. It lets Cloudoptics see whether your AWS budgets have budget "
    "actions, for the budget guardrail check. It adds one read-only permission to the billing "
    "role."
)


def update_note(*, split: bool, scaling: bool, guardrail: bool) -> str:
    """What an optional update adds, said for the update the stack would actually get (review
    I3 of #164): split cost data (no permission change), the map role's scaling reads, and the
    billing role's budget-action read (2.4.0)."""
    if not guardrail:
        if not split:
            return SCALING_UPDATE_NOTE
        return SPLIT_AND_SCALING_UPDATE_NOTE if scaling else OPTIONAL_UPDATE_NOTE
    if not (split or scaling):
        return GUARDRAIL_UPDATE_NOTE
    adds = []
    if split:
        adds.append(
            "lets you add AWS split cost data (containers and NAT gateway traffic) to your bill "
            "export"
        )
    if scaling:
        adds.append(
            "lets the application map read how your servers, containers and functions scale"
        )
    adds.append("lets Cloudoptics see whether your AWS budgets have budget actions")
    changes = (
        "It changes the application map role and adds one read-only permission to the billing role."
        if scaling
        else "It adds one read-only permission to the billing role."
    )
    return f"This update is optional. It {', '.join(adds[:-1])} and {adds[-1]}. {changes}"


LEGACY_STACK_NAMES = (STACK_NAME, RESOURCE_STACK_NAME, STACKSET_STACK_NAME)
# The single stack's roles have their own names: CloudFormation refuses to create a stack whose
# named roles already exist, and the older stacks' roles are only removed once it is running.
ACCESS_BILLING_ROLE_NAME = "CloudopticsBillingReader"
ACCESS_RESOURCE_ROLE_NAME = "CloudopticsResourceReader"
MAP_ROLE_NAME = "CloudopticsMapReader"  # opt-in, template 2.1.0 (ADR-023)


def new_external_id() -> str:
    """At least 32 characters (PRD FR-CON-01), from the set IAM allows in ExternalId."""
    return secrets.token_urlsafe(32)


def billing_role_arn(aws_account_id: str, stack_name: str | None = None) -> str:
    name = ACCESS_BILLING_ROLE_NAME if stack_name == ACCESS_STACK_NAME else BILLING_ROLE_NAME
    return f"arn:aws:iam::{aws_account_id}:role/{name}"


def map_role_arn(account_id: str) -> str:
    """The application map role in a verified account (never a value a callback carried)."""
    return f"arn:aws:iam::{account_id}:role/{MAP_ROLE_NAME}"


# The StackSet the single stack uses to give member accounts their resource role.
MEMBER_STACKSET_NAME = "cloudoptics-resource-access"


def member_rollout(session: AssumedSession, config: Config | None = None) -> dict[str, str] | str:
    """Each member account's rollout of the resource role, in plain words, by account ID.

    Read with the payer's billing role (2.0.1 may read its own StackSet). When it cannot
    be read, the AWS error code instead, e.g. StackSetNotFoundException or AccessDenied.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    cfn = session.client("cloudformation", STACK_REGION, config=config or CLIENT_CONFIG)
    found: dict[str, str] = {}
    try:
        for page in cfn.get_paginator("list_stack_instances").paginate(
            StackSetName=MEMBER_STACKSET_NAME
        ):
            for item in page.get("Summaries", []):
                found[item["Account"]] = _rollout_words(item)
    except ClientError as exc:
        return str(exc.response.get("Error", {}).get("Code") or "Error")
    except BotoCoreError as exc:
        return type(exc).__name__
    return found


def _rollout_words(item: dict[str, Any]) -> str:
    detail = (item.get("StackInstanceStatus") or {}).get("DetailedStatus", "")
    reason = (item.get("StatusReason") or "").strip()
    if detail in ("PENDING", "RUNNING"):
        return "AWS is adding the read-only role to this account now."
    if detail == "SUCCEEDED" or item.get("Status") == "CURRENT":
        return "The role is in place. Check now in a minute; AWS can take that long to use it."
    if detail == "SKIPPED_SUSPENDED_ACCOUNT":
        return "AWS skipped this account because it is suspended."
    words = "AWS could not add the read-only role to this account"
    words += f": {reason}" if reason else "."
    return words


def resource_role_arn(aws_account_id: str, stack_name: str | None = None) -> str:
    """Member accounts get the role from the connection's stack, so it has the same name."""
    name = ACCESS_RESOURCE_ROLE_NAME if stack_name == ACCESS_STACK_NAME else RESOURCE_ROLE_NAME
    return f"arn:aws:iam::{aws_account_id}:role/{name}"


def quick_create_url(
    template_url: str,
    *,
    external_id: str,
    principal_arn: str,
    create_cur_export: bool,
    existing_bucket: str | None = None,
    stack_name: str = STACK_NAME,
) -> str:
    params = {
        "templateURL": template_url,
        "stackName": stack_name,
        "param_ExternalId": external_id,
        "param_CloudopticsPrincipalArn": principal_arn,
        "param_CreateCurExport": "true" if create_cur_export else "false",
    }
    if existing_bucket:
        params["param_ExistingCurBucketName"] = existing_bucket
    return (
        f"https://{STACK_REGION}.console.aws.amazon.com/cloudformation/home"
        f"?region={STACK_REGION}#/stacks/create/review?{urlencode(params)}"
    )


def resource_quick_create_url(template_url: str, *, external_id: str, principal_arn: str) -> str:
    """The resource role is IAM only (global), so the billing stack's region works too."""
    params = {
        "templateURL": template_url,
        "stackName": RESOURCE_STACK_NAME,
        "param_ExternalId": external_id,
        "param_CloudopticsPrincipalArn": principal_arn,
    }
    return (
        f"https://{STACK_REGION}.console.aws.amazon.com/cloudformation/home"
        f"?region={STACK_REGION}#/stacks/create/review?{urlencode(params)}"
    )


def stackset_quick_create_url(
    template_url: str, *, external_id: str, principal_arn: str, resource_template_url: str
) -> str:
    """One stack in the management account that rolls the resource role out to members."""
    params = {
        "templateURL": template_url,
        "stackName": STACKSET_STACK_NAME,
        "param_ExternalId": external_id,
        "param_CloudopticsPrincipalArn": principal_arn,
        "param_ResourceTemplateUrl": resource_template_url,
    }
    return (
        f"https://{STACK_REGION}.console.aws.amazon.com/cloudformation/home"
        f"?region={STACK_REGION}#/stacks/create/review?{urlencode(params)}"
    )


def access_quick_create_url(
    template_url: str,
    *,
    external_id: str,
    principal_arn: str,
    resource_template_url: str,
    callback_url: str,
    connection_ref: str,
    tenant_id: uuid.UUID,
    enable_map: bool = False,
) -> str:
    """The single stack. ``connection_ref`` is ``i:<intent>`` for a new account (the stack
    reports which account it is in) or ``c:<connection>`` to move or set up one again."""
    params = {
        "templateURL": template_url,
        "stackName": ACCESS_STACK_NAME,
        "param_ExternalId": external_id,
        "param_CloudopticsPrincipalArn": principal_arn,
        "param_ResourceTemplateUrl": resource_template_url,
        "param_CallbackUrl": callback_url,
        "param_ConnectionRef": connection_ref,
        "param_TenantId": str(tenant_id),
    }
    if enable_map:
        params["param_EnableApplicationMap"] = "true"
    return (
        f"https://{STACK_REGION}.console.aws.amazon.com/cloudformation/home"
        f"?region={STACK_REGION}#/stacks/create/review?{urlencode(params)}"
    )


def stack_console_url(stack_name: str = ACCESS_STACK_NAME) -> str:
    """The stack's page in the AWS console, where Update and Delete are."""
    return (
        f"https://{STACK_REGION}.console.aws.amazon.com/cloudformation/home"
        f"?region={STACK_REGION}#/stacks/stackinfo?{urlencode({'stackId': stack_name})}"
    )


def stack_update_url(template_url: str, stack_name: str = ACCESS_STACK_NAME) -> str:
    """Opens AWS's Update stack page for the stack with the new template already chosen.

    AWS documents quick-create links for new stacks only; for updates the console takes the
    same templateURL on its update page. The app keeps the template address on screen too,
    in case AWS ever stops filling it in.
    """
    query = urlencode({"stackId": stack_name, "templateURL": template_url})
    return (
        f"https://{STACK_REGION}.console.aws.amazon.com/cloudformation/home"
        f"?region={STACK_REGION}#/stacks/update/template?{query}"
    )


def version_tuple(version: str | None) -> tuple[int, ...]:
    try:
        return tuple(int(p) for p in (version or "0").split("."))
    except ValueError:
        return (0,)


def session_name(tenant_id: uuid.UUID, job: str) -> str:
    """``cloudoptics-<tenant>-<job>`` (FR-CON-04), within the 64-character STS limit."""
    return f"cloudoptics-{tenant_id.hex[:20]}-{job}"[:64]


# Adaptive retries back off on throttling and rate-limit each client with a token bucket
# (WBS CC-13), so a busy account slows CloudOptics down instead of failing its scan.
CLIENT_CONFIG = Config(retries={"mode": "adaptive", "max_attempts": 8})
# AWS calls a person waits for (the scan check's AssumeRole per account and its rollout read,
# ADR-029 §8): botocore's defaults are 60 s to connect and 60 s per read, and AssumeRole had
# no Config at all, so one stuck call could take minutes. Two attempts of at most 2 s to
# connect and 4 s to read; the route's deadline (routes.CHECK_DEADLINE_S) bounds the total.
CHECK_CONFIG = Config(
    connect_timeout=2, read_timeout=4, retries={"mode": "standard", "total_max_attempts": 2}
)


@dataclass(frozen=True)
class AssumedSession:
    session: Any  # boto3.Session

    def client(
        self, service: str, region: str = STACK_REGION, config: Config = CLIENT_CONFIG
    ) -> Any:
        return self.session.client(service, region_name=region, config=config)


class CredentialSource(Protocol):
    """Broker credentials that expire (``RolesAnywhereCredentials``)."""

    role_arn: str

    def fetch(self) -> dict[str, Any]: ...


log = logging.getLogger(__name__)

# Broker credentials are renewed this long before they expire.
REFRESH_BEFORE = timedelta(minutes=5)
#: How long a caller with no usable broker credentials waits for another caller's renewal
#: (ADR-029 §8): past one bounded renewal (``CHECK_CONFIG``: two attempts of at most 2 s to
#: connect and 4 s to read), so a stalled renewal never holds a thread for good.
RENEW_WAIT_S = 15.0


class BrokerRenewalError(ClientError):
    """AWS refused to renew Cloudoptics' own credentials (the broker role, or the process
    identity's): an answer about us, never about a customer's role (``about_us``), so no check
    counts it as "no access" or "role gone" (ADR-029 §8). AWS's code is kept."""


class RenewalInProgress(TimeoutError):  # noqa: N818 (an outcome, like CouldNotCheck)
    """A caller with no usable broker credentials waited ``RENEW_WAIT_S`` for another caller's
    renewal, which had not ended: no answer yet, about us. Its own type, so the staff alert
    (``connectors.ourside``) tells it from any other timeout (#272 review N12)."""


def _answer(exc: Exception) -> str:
    """What a failed AWS call is logged as: AWS's error code, or the exception's type; never
    its message."""
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code", "ClientError"))
    return type(exc).__name__


#: AWS answering about the caller's own credentials, not the customer's role: STS's common
#: error types (ExpiredTokenException, IncompleteSignature, MissingAuthenticationToken,
#: OptInRequired, RequestExpired, UnrecognizedClientException), AssumeRole's ExpiredToken,
#: and InvalidClientTokenId, the code STS answers for an unknown or revoked key (ADR-029 §8,
#: "Where the documents disagree"). botocore treats ExpiredToken and ExpiredTokenException
#: as invalid credentials too (``botocore.utils.INVALID_CREDENTIAL_ERROR_CODES``). And
#: SignatureDoesNotMatch: "the signature value in your HTTP request to AWS did not match the
#: signature that the AWS service calculated", one cause being "The secret access key does not
#: match the access key ID" (IAM user guide, "Troubleshoot Signature Version 4 signing", read
#: 1 Jan 2027): our signature, which no customer's role can cause (#272 review S4).
OUR_CREDENTIALS = frozenset(
    {
        "ExpiredToken",
        "ExpiredTokenException",
        "IncompleteSignature",
        "InvalidClientTokenId",
        "MissingAuthenticationToken",
        "OptInRequired",
        "RequestExpired",
        "SignatureDoesNotMatch",
        "UnrecognizedClientException",
    }
)


def about_us(exc: BaseException) -> bool:
    """Whether AWS answered about Cloudoptics' own credentials (a refused renewal of the
    broker's, or one of ``OUR_CREDENTIALS``) rather than about the customer's role. Such an
    answer is never "no access", "map lost" or "role gone": the caller keeps what it knew."""
    return isinstance(exc, BrokerRenewalError) or (
        isinstance(exc, ClientError) and _answer(exc) in OUR_CREDENTIALS
    )


#: AWS's "not now" answers: throttling (the boto3 retries guide's standard-mode throttling
#: codes; STS documents ``ThrottlingException``) and server errors (HTTP 500 and above; STS
#: documents ``InternalFailure`` 500 and ``ServiceUnavailable`` 503). They say nothing about
#: whether the role can be assumed, so no check treats them as an answer (ADR-029 §8).
THROTTLED = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "ThrottledException",
        "RequestThrottledException",
        "TooManyRequestsException",
        "ProvisionedThroughputExceededException",
        "TransactionInProgressException",
        "RequestLimitExceeded",
        "BandwidthLimitExceeded",
        "LimitExceededException",
        "RequestThrottled",
        "SlowDown",
        "EC2ThrottledException",
    }
)


def not_now(exc: ClientError) -> bool:
    """Whether AWS answered "not now" (throttled, or a server error) rather than yes or no."""
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
    return _answer(exc) in THROTTLED or int(status) >= 500


def no_answer(exc: BaseException) -> bool:
    """Whether a failed AWS call says nothing about the customer's role: AWS answered about our
    own credentials (``about_us``) or "not now" (``not_now``), or never answered (botocore's
    ``BotoCoreError``: unreachable, timed out). Nothing is decided on it (ADR-029 §8)."""
    return isinstance(exc, BotoCoreError) or (
        isinstance(exc, ClientError) and (about_us(exc) or not_now(exc))
    )


@dataclass(frozen=True)
class RenewalFailure:
    """A renewal of our own credentials that failed while the current ones still worked
    (``SessionFactory._renewed`` logs "broker credentials not renewed"): when, which
    (``broker_role``: the broker role's session; ``roles_anywhere``: the session from IAM Roles
    Anywhere) and the error, with no traceback. The staff alert (``connectors.ourside``) records
    those that were refusals: the first sign of an outage, minutes before the current
    credentials expire (#272 review N7)."""

    at: datetime
    renewing: Literal["broker_role", "roles_anywhere"]
    error: BaseException


#: The most kept between two runs of the staff alert (the newest).
RENEWAL_FAILURES_KEPT = 20


class _Renewal(threading.Event):
    """A renewal in progress, set when it ends. ``failed``: what it raised with nothing usable
    left, for the callers that waited on it (``_renewed``)."""

    def __init__(self) -> None:
        super().__init__()
        self.failed: BaseException | None = None


def _raised_again(exc: BaseException) -> BaseException:
    """A renewal's failure, for a caller that waited on it: a new exception of the same kind and
    code, so no two threads raise the same object (#272 review S5, R11). botocore pickles
    every ``ClientError`` as a plain one, so the refusal is built again as
    ``BrokerRenewalError``."""
    if isinstance(exc, ClientError):
        return BrokerRenewalError(exc.response, exc.operation_name)
    try:
        return copy.copy(exc)
    except Exception:
        return RenewalInProgress("the broker's credentials are being renewed or could not be")


@dataclass
class _Renewable:
    """Credentials renewed before they expire, by one caller at a time (``_renewed``)."""

    session: Any = None
    expires: datetime | None = None
    renewing: _Renewal | None = None

    def usable(self, now: datetime, margin: timedelta = timedelta(0)) -> Any:
        if self.session is None or self.expires is None or self.expires - now <= margin:
            return None
        return self.session


class SessionFactory:
    """Assumes customer roles from the broker identity.

    The broker's own credentials come from ``credentials`` when given: IAM Roles Anywhere
    (ADR-007), fetched again five minutes before they expire. Without it they come from
    boto3's default chain (the IAM user key on App Platform staging, the explicit fallback).
    With ``broker_role_arn`` set, and different from the role Roles Anywhere already gives,
    those credentials may only assume Cloudoptics' broker role; that role (the principal
    customers trust) then assumes the customer's role with its External ID. Every session is
    reused until five minutes before it expires. Thread-safe: AWS calls run in a threadpool.
    """

    def __init__(
        self,
        base: Any = None,
        broker_role_arn: str | None = None,
        make_session: Callable[..., Any] = boto3.Session,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        credentials: CredentialSource | None = None,
    ) -> None:
        self._credentials = credentials
        self._base = base if base is not None or credentials else make_session()
        if credentials and broker_role_arn == credentials.role_arn:
            broker_role_arn = None  # Roles Anywhere already gives the broker role
        self._broker_role_arn = broker_role_arn
        self._make_session = make_session
        self._clock = clock
        self._process = _Renewable()
        self._broker = _Renewable()
        self._clients: dict[tuple[str, str, Config | None], tuple[Any, Any]] = {}
        self._lock = threading.RLock()
        self._renewal_failures: list[RenewalFailure] = []

    def _from_credentials(self, creds: dict[str, Any]) -> Any:
        return self._make_session(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
        )

    def _renewed(self, held: _Renewable, renew: Callable[[], dict[str, Any]]) -> Any:
        """``held``'s session, renewed first when it is due (``REFRESH_BEFORE``).

        The renewal is a network call (STS, Roles Anywhere) and is made without the factory's
        lock: one caller renews while the others keep using the current credentials until
        they expire, so a slow or stalled renewal holds no one else up. A caller with nothing
        usable waits for that renewal at most ``RENEW_WAIT_S``: it gets the renewed credentials,
        or what the renewal failed with (a refusal is a refusal for every caller, #272 review
        S5), or ``RenewalInProgress`` when it has not ended.

        A renewal that fails while the current credentials are still valid is logged (AWS's
        code or the type) and the renewer uses them too; the next caller tries again. They are
        checked again once the renewal has failed, since a slow refusal can outlast them. With
        nothing usable, AWS refusing is raised as ``BrokerRenewalError``: about us, not about
        the customer's role the caller wanted."""
        with self._lock:
            now = self._clock()
            fresh = held.usable(now, REFRESH_BEFORE)
            if fresh is not None:
                return fresh
            current = held.usable(now)
            event = held.renewing
            mine = event is None
            if event is None:
                held.renewing = event = _Renewal()
        if not mine:
            if current is not None:
                return current
            if event.wait(RENEW_WAIT_S):
                with self._lock:
                    renewed = held.usable(self._clock())
                if renewed is not None:
                    return renewed
                if event.failed is not None:
                    raise _raised_again(event.failed)
            raise RenewalInProgress("the broker's credentials are being renewed or could not be")
        try:
            try:
                creds = renew()
            except Exception as exc:
                with self._lock:  # still valid now, after a renewal that may have been slow
                    current = held.usable(self._clock())
                if current is not None:
                    log.warning(
                        "broker credentials not renewed, the current ones are used until they "
                        "expire: %s",
                        _answer(exc),
                    )
                    self._failed_renewal(held, exc)
                    return current
                if isinstance(exc, ClientError) and not isinstance(exc, BrokerRenewalError):
                    refused = BrokerRenewalError(exc.response, exc.operation_name)
                    event.failed = refused
                    raise refused from exc
                event.failed = exc
                raise
            session = self._from_credentials(creds)
            with self._lock:
                held.session, held.expires = session, creds["Expiration"]
            return session
        finally:
            with self._lock:
                held.renewing = None
            event.set()

    def _failed_renewal(self, held: _Renewable, exc: Exception) -> None:
        renewing: Literal["broker_role", "roles_anywhere"] = (
            "roles_anywhere" if held is self._process else "broker_role"
        )
        failure = RenewalFailure(self._clock(), renewing, exc.with_traceback(None))
        with self._lock:
            kept = self._renewal_failures[-(RENEWAL_FAILURES_KEPT - 1) :]
            self._renewal_failures = [*kept, failure]

    def renewal_failures(self) -> list[tuple[RenewalFailure, timedelta]]:
        """The renewals that failed while the current credentials still worked, since the last
        call (``RenewalFailure``), oldest first, each with how long ago it failed by this
        factory's clock, so the caller places it on its own clock (#272 review N9). Each is
        returned once, unless given back (``give_back_renewal_failures``)."""
        with self._lock:
            now = self._clock()
            taken, self._renewal_failures = self._renewal_failures, []
        return [(failure, now - failure.at) for failure in taken]

    def give_back_renewal_failures(self, failures: Sequence[RenewalFailure]) -> None:
        """Failures taken by ``renewal_failures`` that the caller could not record (its
        transaction failed, #272 review N8): the next call returns them again, before any newer
        one. The newest ``RENEWAL_FAILURES_KEPT`` are kept."""
        with self._lock:
            kept = [*failures, *self._renewal_failures]
            self._renewal_failures = kept[-RENEWAL_FAILURES_KEPT:]

    def _process_session(self) -> Any:
        if self._credentials is None:
            return self._base
        return self._renewed(self._process, self._credentials.fetch)

    def _source(self) -> Any:
        if not self._broker_role_arn:
            return self._process_session()
        role_arn = self._broker_role_arn

        def renew() -> dict[str, Any]:
            # Bounded like a request's AWS calls (ADR-029 §8): botocore's defaults would let
            # a stalled STS take minutes, and every caller due a renewal would wait on it.
            sts = self._process_session().client(
                "sts", region_name=STACK_REGION, config=CHECK_CONFIG
            )
            creds: dict[str, Any] = sts.assume_role(
                RoleArn=role_arn, RoleSessionName="cloudoptics-broker", DurationSeconds=3600
            )["Credentials"]
            return creds

        return self._renewed(self._broker, renew)

    def broker_session(self) -> Any:
        """The broker's own session. Its callers build their clients from it themselves,
        outside the factory's lock: the price source (``costmap/price_source.py``) and Google
        Cloud's federation (``providers/gcp/client.py``), both in the worker only. A client
        that several threads share should come from ``broker_client`` instead."""
        return self._source()

    def broker_client(
        self, service: str, region: str, config: Config | None = CLIENT_CONFIG
    ) -> Any:
        """A client on the broker session, rebuilt only when the session was renewed; one per
        ``config`` (a request's KMS calls use ``CHECK_CONFIG``, ADR-029 §8). Every thread
        shares it: boto3's clients are thread-safe, its sessions are not ("Session objects
        are not thread safe and should not be shared across threads and processes", boto3
        Session guide), so the clients made here are made under the lock. ``broker_session``
        hands the same session to callers that make their own clients without it (the
        worker's price source and Google Cloud federation; ADR-029 §8)."""
        session = self._source()
        key = (service, region, config)  # a Config hashes by identity
        with self._lock:
            held = self._clients.get(key)
            if held is None or held[0] is not session:
                held = (session, session.client(service, region_name=region, config=config))
                self._clients[key] = held
            return held[1]

    def assume(
        self, role_arn: str, external_id: str, name: str, *, config: Config | None = None
    ) -> AssumedSession:
        """AssumeRole with the customer's External ID; ``config`` bounds the STS call (a
        request passes ``CHECK_CONFIG``; jobs keep botocore's defaults). The STS client is the
        broker's shared one (``broker_client``), so threads calling this at once (the scan
        check's accounts, in parallel) never use the broker's session together; each gets
        its own session for the customer's role."""
        sts = self.broker_client("sts", STACK_REGION, config)
        creds = sts.assume_role(
            RoleArn=role_arn,
            RoleSessionName=name,
            ExternalId=external_id,
            DurationSeconds=3600,
        )["Credentials"]
        return AssumedSession(self._from_credentials(creds))
