"""/v1/tenants/{t}/connections (docs/09 §3.2 "Cloud accounts & connections")."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal

import anyio.to_thread
from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from cloudoptics import providers
from cloudoptics.audit import log as audit
from cloudoptics.billing import service as billing_service
from cloudoptics.connectors import accounts, aws, crypto
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.service import (
    LIST_CONNECTIONS,
    ConnectionNotFoundError,
    check_stack_removed,
    get_connection,
    get_session_factory,
    mark_disconnected,
    open_external_id,
    read_external_id,
    ready_to_read,
    record_delete_ignored,
    run_validation,
    secret_tag,
    store_external_id,
)
from cloudoptics.connectors.validation import CouldNotCheck
from cloudoptics.identity.deps import AdminAccess, Session, TenantAccess, ViewerAccess
from cloudoptics.notifications import alerts
from cloudoptics.platform import db
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.base import ProviderName
from cloudoptics.providers.registry import CONNECTION_PROVIDER

router = APIRouter(prefix="/v1/tenants/{tenant_id}/connections", tags=["connections"])
log = logging.getLogger(__name__)
accounts_router = APIRouter(prefix="/v1/tenants/{tenant_id}/accounts", tags=["connections"])

AccountType = Literal["management", "standalone"]


class ConnectionCreate(ApiModel):
    aws_account_id: str = Field(pattern=r"^\d{12}$")
    account_type: AccountType = "standalone"
    create_cur_export: bool = True
    existing_cur_bucket_name: str | None = Field(
        default=None, pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$"
    )


class PermissionCheck(ApiModel):
    id: str
    label: str
    status: Literal["ok", "warning", "error", "skipped"]
    message: str
    hint: str | None = None


class Connection(ApiModel):
    id: uuid.UUID
    aws_account_id: str
    account_type: AccountType
    role_arn: str
    status: str
    create_cur_export: bool
    cur_bucket: str | None
    cur_prefix: str | None
    cur_export_arn: str | None
    permission_checks: list[PermissionCheck]
    last_error: dict[str, Any] | None
    last_validated_at: datetime | None
    created_at: datetime
    stack_name: str
    # The single stack's version as last reported; None while on the older stacks.
    stack_version: str | None = None
    # The cloud (ADR-018); added after the other fields so AWS responses only gain this key.
    provider: ProviderName = "aws"
    # How the secret was obtained: ``oauth`` for a DigitalOcean sign-in (ADR-021), which the
    # Connections page offers to reconnect instead of replacing a token.
    credential_type: Literal["static", "oauth"] = "static"
    # The application map (ADR-023): read-only here; the stack's callback and the role check
    # set it, no request body does.
    map_access: Literal["off", "requested", "on", "lost"] = "off"


class ConnectionSetup(ApiModel):
    connection: Connection
    external_id: str
    quick_create_url: str | None
    template_url: str
    template_download_url: str
    resource_template_url: str
    resource_template_download_url: str
    resource_quick_create_url: str | None
    # Management connections only: one stack that deploys the role to every member account.
    resource_stackset_quick_create_url: str | None
    resource_stackset_download_url: str
    stack_region: str = aws.STACK_REGION
    principal_arn: str
    # The single stack (cloudoptics-access): moves this connection to it, or sets it up again.
    access_quick_create_url: str | None
    access_template_url: str
    access_template_download_url: str
    callback_url: str
    connection_ref: str
    # The newest version customers can get (Settings.access_template_published), never newer.
    latest_stack_version: str
    # True when the stack is older than the latest version (or still the older stacks).
    update_available: bool
    # True when the only update is one the stack does not need (aws.OPTIONAL_UPDATE_FROM), with
    # the note that says what it adds.
    update_optional: bool = False
    update_note: str | None = None
    # True when the optional update brings the split cost data switch (the page links to it).
    update_adds_split: bool = False
    stack_console_url: str
    # AWS's Update stack page for this stack with the latest template already chosen.
    stack_update_url: str


class AccountAccess(ApiModel):
    aws_account_id: str
    access: bool
    # The AWS error code when the resource role could not be assumed (e.g. AccessDenied).
    error: str | None
    # For a member account still without access: how AWS's rollout of the role is going.
    rollout: str | None = None


class ScanStarted(ApiModel):
    """``queued`` on staging and production; the result itself when jobs run inline.

    ``accounts`` is the role check done in the request, so the answer is immediate even
    when the full scan runs later on the worker.
    """

    status: Literal["queued", "succeeded", "partial", "skipped"]
    accounts: list[AccountAccess]


class ValidationAccepted(ApiModel):
    connection_id: uuid.UUID
    status: Literal["validating"] = "validating"


def _to_model(row: Any) -> Connection:
    return Connection.model_validate(row._mapping)


def access_link(
    settings: Any,
    *,
    external_id: str,
    connection_ref: str,
    tenant_id: uuid.UUID,
    enable_map: bool = False,
) -> str | None:
    if not settings.cfn_quick_create_enabled:
        return None
    return aws.access_quick_create_url(
        settings.cfn_access_template_url,
        external_id=external_id,
        principal_arn=settings.cloudoptics_principal_arn,
        resource_template_url=settings.cfn_resource_template_url,
        callback_url=f"{settings.public_api_url}/v1/cfn/callback",
        connection_ref=connection_ref,
        tenant_id=tenant_id,
        enable_map=enable_map,
    )


def _setup(row: Any, external_id: str) -> ConnectionSetup:
    settings = get_settings()
    on_access_stack = row.stack_name == aws.ACCESS_STACK_NAME
    version = aws.version_tuple(row.stack_version)
    # Only what is published (owner action O1 for 2.3.0) is shown or offered.
    latest = min(
        aws.version_tuple(aws.ACCESS_TEMPLATE_VERSION),
        aws.version_tuple(settings.access_template_published),
    )
    update_available = not on_access_stack or version < latest
    only_optional = (
        update_available
        and on_access_stack
        and version >= aws.version_tuple(aws.OPTIONAL_UPDATE_FROM)
    )
    # An update that only adds the optional split cost data is offered with that offer (owner
    # test T11, and the template published): before that the Update button would apply the
    # hosted copy, still the older version, and the banner would never clear. A stack that
    # already has it (2.2.0) is not asked to update for it: 2.3.0 only adds map-role scaling
    # reads (ADR-024 section 1).
    wants_split = version < aws.version_tuple(aws.SPLIT_TEMPLATE_VERSION)
    split_offer = wants_split and settings.costmap_split_offer
    # 2.3.0's scaling reads matter only where deployment advice is on (owner action O9, after
    # O1 publishes 2.3.0) and the map role exists; a 2.3.0 stack already has them.
    scaling = aws.version_tuple(aws.SCALING_TEMPLATE_VERSION)
    adds_scaling = row.map_access == "on" and version < scaling <= latest
    scaling_offer = adds_scaling and settings.deploy_enabled(row.tenant_id)
    # 2.4.0's budget-action read matters while the guardrail check is on (ADR-026), once the
    # owner publishes 2.4.0.
    guardrail = aws.version_tuple(aws.GUARDRAIL_TEMPLATE_VERSION)
    adds_guardrail = version < guardrail <= latest
    guardrail_offer = adds_guardrail and settings.guardrail_check
    update_optional = only_optional and (split_offer or scaling_offer or guardrail_offer)
    if only_optional and not update_optional:
        update_available = False
    return ConnectionSetup(
        connection=_to_model(row),
        external_id=external_id,
        quick_create_url=None
        if not settings.cfn_quick_create_enabled
        else aws.quick_create_url(
            settings.cfn_billing_template_url,
            external_id=external_id,
            principal_arn=settings.cloudoptics_principal_arn,
            create_cur_export=row.create_cur_export,
            existing_bucket=row.cur_bucket,
            stack_name=row.stack_name,
        ),
        template_url=settings.cfn_billing_template_url,
        template_download_url=f"{settings.cfn_template_download_base}/billing-role.yaml",
        resource_template_url=settings.cfn_resource_template_url,
        resource_template_download_url=f"{settings.cfn_template_download_base}/resource-role.yaml",
        resource_quick_create_url=aws.resource_quick_create_url(
            settings.cfn_resource_template_url,
            external_id=external_id,
            principal_arn=settings.cloudoptics_principal_arn,
        )
        if settings.cfn_quick_create_enabled
        else None,
        resource_stackset_quick_create_url=aws.stackset_quick_create_url(
            # Hosted next to resource-role.yaml (infra/aws/bootstrap.py uploads both).
            settings.cfn_resource_template_url.rsplit("/", 1)[0] + "/resource-stackset.yaml",
            external_id=external_id,
            principal_arn=settings.cloudoptics_principal_arn,
            resource_template_url=settings.cfn_resource_template_url,
        )
        if settings.cfn_quick_create_enabled and row.account_type == "management"
        else None,
        resource_stackset_download_url=(
            f"{settings.cfn_template_download_base}/resource-stackset.yaml"
        ),
        principal_arn=settings.cloudoptics_principal_arn,
        access_quick_create_url=access_link(
            settings, external_id=external_id, connection_ref=f"c:{row.id}", tenant_id=row.tenant_id
        ),
        access_template_url=settings.cfn_access_template_url,
        access_template_download_url=(
            f"{settings.cfn_template_download_base}/cloudoptics-access.yaml"
        ),
        callback_url=f"{settings.public_api_url}/v1/cfn/callback",
        connection_ref=f"c:{row.id}",
        update_available=update_available,
        update_optional=update_optional,
        update_note=None
        if not update_optional
        else aws.update_note(split=split_offer, scaling=adds_scaling, guardrail=adds_guardrail),
        update_adds_split=update_optional and split_offer,
        latest_stack_version=".".join(str(part) for part in latest),
        stack_console_url=aws.stack_console_url(row.stack_name),
        stack_update_url=aws.stack_update_url(settings.cfn_access_template_url),
    )


async def _load(session: Session, connection_id: uuid.UUID) -> Any:
    try:
        return await get_connection(session, connection_id)
    except ConnectionNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found") from exc


@router.post("", response_model=ConnectionSetup, status_code=status.HTTP_201_CREATED)
async def create_connection(
    body: ConnectionCreate, request: Request, access: AdminAccess, session: Session
) -> ConnectionSetup:
    # A new data key, when the tenant's is not cached, before anything is written or locked:
    # KMS is called with the connection given back (ADR-029 §8).
    await crypto.ready(session, access.tenant_id, encrypting=True)
    external_id = aws.new_external_id()
    existing = (
        await session.execute(
            text(
                "SELECT id, status FROM cloud_connection WHERE provider = 'aws' "
                "AND provider_account_id = :acct"
            ),
            {"acct": body.aws_account_id},
        )
    ).one_or_none()
    if existing is not None and existing.status != "disconnected":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This AWS account is already connected to this workspace. Use Set up again or "
            "Disconnect on the Connections page.",
        )
    await billing_service.ensure_cloud_account_room(session, access.tenant_id)
    if existing is not None:
        return await _reconnect(existing.id, body, external_id, request, access, session)
    connection_id = uuid7()
    try:
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO cloud_connection (id, tenant_id, provider_account_id, "
                    "account_type, "
                    "role_arn, external_id_enc, stack_name, create_cur_export, cur_bucket, "
                    "created_by) VALUES (:id, :t, :acct, :type, :arn, :ext, :stack, :cur, "
                    ":bucket, :by)"
                ),
                {
                    "id": connection_id,
                    "t": access.tenant_id,
                    "acct": body.aws_account_id,
                    "type": body.account_type,
                    "arn": aws.billing_role_arn(body.aws_account_id),
                    "ext": crypto.waited(get_encryptor()).encrypt(external_id, access.tenant_id),
                    "stack": aws.STACK_NAME,
                    "cur": body.create_cur_export and not body.existing_cur_bucket_name,
                    "bucket": body.existing_cur_bucket_name,
                    "by": access.user.id,
                },
            )
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This AWS account is already connected to this workspace.",
        ) from exc
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="connection.created",
        target_type="cloud_connection",
        target_id=str(connection_id),
        after={"awsAccountId": body.aws_account_id, "accountType": body.account_type},
    )
    return _setup(await _load(session, connection_id), external_id)


async def _reconnect(
    connection_id: uuid.UUID,
    body: ConnectionCreate,
    external_id: str,
    request: Request,
    access: TenantAccess,
    session: Session,
) -> ConnectionSetup:
    """A disconnected account connected again: same row (its cost history stays), fresh
    External ID and settings, back to pending until the new stack is checked.

    The old stack's version goes with its name: nothing has reported for the new External
    ID yet, so the 6-hourly safety net (jobs.STRANDED) leaves the connection alone until the
    new stack's callback (the #236 verify's R1). Every decision made on the version also
    checks that the stack is the access stack, which the older name set here is not, so the
    setup offered and the pages shown are the same; the version itself reads as none, which
    is what it means on the older stacks."""
    await session.execute(
        text(
            "UPDATE cloud_connection SET status = 'pending', health = NULL, account_type = :type, "
            "role_arn = :arn, external_id_enc = :ext, stack_name = :stack, stack_version = NULL, "
            "create_cur_export = :cur, cur_bucket = :bucket, cur_prefix = NULL, "
            "cur_region = NULL, cur_export_arn = NULL, permission_checks = '[]', "
            "last_error = NULL, last_validated_at = NULL, account_verified_at = NULL, "
            "pending_stack = NULL, created_by = :by WHERE id = :id"
        ),
        {
            "id": connection_id,
            "type": body.account_type,
            "arn": aws.billing_role_arn(body.aws_account_id),
            "ext": crypto.waited(get_encryptor()).encrypt(external_id, access.tenant_id),
            "stack": aws.STACK_NAME,
            "cur": body.create_cur_export and not body.existing_cur_bucket_name,
            "bucket": body.existing_cur_bucket_name,
            "by": access.user.id,
        },
    )
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="connection.reconnected",
        target_type="cloud_connection",
        target_id=str(connection_id),
        before={"status": "disconnected"},
        after={"awsAccountId": body.aws_account_id, "accountType": body.account_type},
    )
    return _setup(await _load(session, connection_id), external_id)


@router.get("", response_model=list[Connection])
async def list_connections(access: ViewerAccess, session: Session) -> list[Connection]:
    rows = await session.execute(LIST_CONNECTIONS)
    return [_to_model(r) for r in rows]


@router.get("/{connection_id}", response_model=Connection)
async def get_connection_detail(
    connection_id: uuid.UUID, access: ViewerAccess, session: Session
) -> Connection:
    return _to_model(await _load(session, connection_id))


@router.get("/{connection_id}/setup", response_model=ConnectionSetup)
async def get_setup(
    connection_id: uuid.UUID, access: AdminAccess, session: Session
) -> ConnectionSetup:
    row = await _load(session, connection_id)
    if row.provider != "aws":
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Only AWS connections are set up with a stack."
        )
    try:  # KMS with nothing held (ADR-029 §8), then the row as it is now
        row = await ready_to_read(session, row, access.tenant_id)
    except ConnectionNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found") from exc
    return _setup(row, await read_external_id(session, row, access.tenant_id, waited=True))


#: "Check again" when AWS gave no answer about the role (ADR-029 §8): the problem shape of the
#: busy answer, so the page shows the title and does not try again on its own (the wait is
#: longer than the web's 30 s).
CHECK_UNAVAILABLE = (
    "We couldn't check this connection just now. Nothing about it has changed; "
    "try again in a few minutes."
)
CHECK_UNAVAILABLE_RETRY_S = 60


@router.post(
    "/{connection_id}/validate",
    response_model=Connection | ValidationAccepted,
    responses={202: {"model": ValidationAccepted}},
)
async def validate(
    connection_id: uuid.UUID,
    request: Request,
    response: Response,
    access: AdminAccess,
    session: Session,
) -> Connection | ValidationAccepted:
    row = await _load(session, connection_id)
    if row.status == "disconnected":
        # Disconnect is final; Reconnect gives the account a new External ID.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This connection is disconnected. Use Reconnect to connect the account again.",
        )
    try:
        queued = await start_validation(
            session, access.tenant_id, connection_id, user_actor(request, access.user.id)
        )
    except CouldNotCheck:
        raise ApiProblem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "check_unavailable",
            CHECK_UNAVAILABLE,
            headers={"Retry-After": str(CHECK_UNAVAILABLE_RETRY_S)},
        ) from None
    if not queued:
        return _to_model(await _load(session, connection_id))
    response.status_code = status.HTTP_202_ACCEPTED
    return ValidationAccepted(connection_id=connection_id)


async def start_validation(
    session: Session,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    actor: audit.Actor,
    *,
    delay_seconds: int = 0,
) -> bool:
    """Validate now (inline jobs, returns False) or queue it for the worker (returns True).

    ``delay_seconds`` holds a queued validation back (a stack's new role may take a moment
    to reach STS). A disconnected connection is never validated.
    """
    if get_settings().jobs_mode == "inline":
        # The connection's provider validates it (ADR-018); AWS runs run_validation as before.
        name = (await session.execute(CONNECTION_PROVIDER, {"c": connection_id})).scalar()
        plugin = providers.find(str(name or "aws"))
        if plugin is None or plugin.connect is None:
            return False
        if plugin.name == "aws":
            result: Any = await run_validation(
                session, tenant_id=tenant_id, connection_id=connection_id, actor=actor
            )
        else:
            result = await plugin.connect.validate(
                session, tenant_id=tenant_id, connection_id=connection_id, actor=actor
            )
        if result is not None and result.health_worsened:
            # After the request's commit, so the worse health is there to read and no
            # connection is held while the email goes.
            alerts.after_commit(session, tenant_id, connection_id)
        return False

    from cloudoptics.connectors.jobs import QUEUED_FOR, defer_validation, stored_tag
    from cloudoptics.platform.jobs import get_job_app

    # The job carries a tag of the External ID it is for: one queued before a reconnect then
    # leaves the reconnected connection alone (3a-HOLD-3b).
    row = (await session.execute(QUEUED_FOR, {"c": connection_id})).one_or_none()
    # Through the process's open pool (the API's lifespan); never open and close the app
    # here, which would close that pool under every other request (ADR-029 §7).
    await defer_validation(
        get_job_app(),
        str(tenant_id),
        str(connection_id),
        stored_tag(row.provider, row.external_id_enc) if row else None,
        delay_seconds=delay_seconds,
    )
    await session.execute(
        text(
            "UPDATE cloud_connection SET status = 'validating' "
            "WHERE id = :c AND status <> 'disconnected'"
        ),
        {"c": connection_id},
    )
    return True


async def start_removal_check(
    session: Session, tenant_id: uuid.UUID, conn: Any, stack_name: str
) -> str:
    """A stack said it was deleted: disconnect once the role can no longer be assumed.

    Inline jobs check straight away and answer ``disconnected`` or ``kept``; queued jobs
    answer ``verifying`` and the worker checks later (``connectors:connection.verify_removed``).
    """
    # The data key was fetched before the callback locked anything (``crypto.ready``).
    tag = secret_tag(crypto.waited(get_encryptor()).decrypt(bytes(conn.external_id_enc), tenant_id))
    if get_settings().jobs_mode == "inline":
        outcome, code = await check_stack_removed(
            session,
            tenant_id=tenant_id,
            connection_id=conn.id,
            stack_name=stack_name,
            tag=tag,
            final=True,
        )
        if outcome == "unknown":
            await record_delete_ignored(session, tenant_id, conn.id, code or "unknown")
            return "kept"
        return outcome

    from cloudoptics.connectors.jobs import defer_removal_check
    from cloudoptics.platform.jobs import get_job_app

    await defer_removal_check(
        get_job_app(), str(tenant_id), str(conn.id), stack_name, tag, attempt=1
    )
    return "verifying"


#: The scan check's outside calls (the External ID's decryption, each account's AssumeRole,
#: the member rollout's read) all end within this many seconds, made while the request holds
#: no connection (ADR-029 §8). With every pool's full wait the request's worst case is 29 s,
#: under App Platform's 30 s request time (ADR-029 §8 has the sum).
CHECK_DEADLINE_S = 8.0
#: The scan check's accounts are checked this many at a time, each in its own thread with its
#: own session (``SessionFactory.assume``), all within ``CHECK_DEADLINE_S``.
CHECK_PARALLEL = 8
#: The error of an account AWS did not answer in time (the deadline, or botocore's own).
TIMED_OUT = "Timeout"


@dataclass
class _Checked:
    """The scan check's outside calls' results, recorded in the request's second transaction."""

    accounts: list[AccountAccess]
    # Accounts AWS gave no answer for (the deadline, AWS unreachable or timed out, or a failure
    # before AWS answered): their stored access is left as it was.
    unchecked: set[str] = field(default_factory=set)
    rollout: dict[str, str] | str | None = None
    # The External ID's ciphertext rewritten under KMS, when the stored one predates KMS.
    upgraded: bytes | None = None


async def _until(
    deadline: float,
    fn: Callable[..., Any],
    *args: Any,
    limiter: anyio.CapacityLimiter | None = None,
) -> Any:
    """``fn`` in the threadpool, given up at ``deadline`` (the event loop's clock): the thread
    is left to finish on its own (botocore's own limits, ``CHECK_CONFIG``) and its result
    dropped, so the request never waits past the deadline. ``limiter`` bounds how many run
    at once (a call still waiting for its turn at the deadline is never started)."""
    async with asyncio.timeout_at(deadline):
        return await anyio.to_thread.run_sync(
            partial(fn, *args), abandon_on_cancel=True, limiter=limiter
        )


def _failure(exc: Exception, what: str, tenant_id: uuid.UUID) -> str:
    """The error recorded for a check that did not finish, logged by type and ids only."""
    if isinstance(exc, TimeoutError | ConnectTimeoutError | ReadTimeoutError):
        failed = TIMED_OUT
    elif isinstance(exc, ClientError):  # "not now", or about our credentials: AWS's code
        failed = str(exc.response.get("Error", {}).get("Code", "ClientError"))
    else:
        failed = type(exc).__name__
    log.warning("scan check %s for tenant %s did not finish: %s", what, tenant_id, failed)
    return failed


async def _check_outside(row: Any, account_ids: list[str], tenant_id: uuid.UUID) -> _Checked:
    """Every AWS call of the scan check, made with no database connection held, within
    ``CHECK_DEADLINE_S``. A failure or the deadline is the account's error, never a 500."""
    from cloudoptics.inventory.scanner import check_access

    loop = asyncio.get_running_loop()
    deadline = loop.time() + CHECK_DEADLINE_S
    factory = get_session_factory()
    try:
        external_id, upgraded = await _until(
            deadline, partial(open_external_id, waited=True), row, tenant_id
        )
    except Exception as exc:  # KMS unreachable or too slow: no account can be checked
        failed = _failure(exc, "of the External ID", tenant_id)
        return _Checked(
            accounts=[
                AccountAccess(aws_account_id=a, access=False, error=failed) for a in account_ids
            ],
            unchecked=set(account_ids),
        )
    checked = _Checked(accounts=[], upgraded=upgraded)
    # The accounts are checked in parallel (one thread and one boto3 session each), so in a
    # large organisation the deadline covers more than the first few.
    limiter = anyio.CapacityLimiter(CHECK_PARALLEL)

    async def check(account_id: str) -> AccountAccess:
        error: str | None
        try:
            if loop.time() >= deadline:
                raise TimeoutError
            error = await _until(
                deadline,
                check_access,
                factory,
                account_id,
                external_id,
                tenant_id,
                row.stack_name,
                limiter=limiter,
            )
        except Exception as exc:
            error = _failure(exc, f"of account {account_id}", tenant_id)
            checked.unchecked.add(account_id)
        return AccountAccess(aws_account_id=account_id, access=error is None, error=error)

    checked.accounts = list(await asyncio.gather(*(check(a) for a in account_ids)))
    if (
        row.stack_name == aws.ACCESS_STACK_NAME
        and row.account_type == "management"
        and any(not a.access for a in checked.accounts)
    ):
        try:
            checked.rollout = await _until(
                deadline, _member_rollout, factory, row.role_arn, external_id, tenant_id
            )
        except Exception as exc:
            checked.rollout = _failure(exc, "of the member rollout", tenant_id)
    return checked


@router.post(
    "/{connection_id}/scan",
    response_model=ScanStarted,
    responses={202: {"model": ScanStarted}},
)
async def scan_resources(
    connection_id: uuid.UUID, response: Response, access: AdminAccess, session: Session
) -> ScanStarted:
    """Check the resource role now, then scan, instead of waiting for the 12-hourly scan.

    The role check calls AWS once per account: the request commits and gives its connection
    back first, and records what it found in a second transaction (ADR-029 §8)."""
    from cloudoptics.inventory.scanner import scan_connection

    first = row = await _usable(session, connection_id)
    if row.provider != "aws":
        return await _scan_provider(row, response, access, session)
    account_ids = await accounts.scan_account_ids(session, connection_id)
    # The first transaction only reads, so a "busy" 503 at resume leaves nothing half done.
    await db.release(session)
    found = await _check_outside(row, account_ids, access.tenant_id)
    await db.resume(session)
    # The connection may have been disconnected or deleted while AWS answered.
    row = await _usable(session, connection_id)
    # Rewritten only while the row still holds the ciphertext that was decrypted (the first
    # transaction's): a secret changed meanwhile (a reconnect) is kept.
    await store_external_id(session, first, found.upgraded)
    checked = found.accounts
    if found.rollout is not None:
        for a in checked:
            if a.access or a.aws_account_id == row.aws_account_id.strip():
                continue
            if isinstance(found.rollout, str):
                a.rollout = await _rollout_problem(session, access.tenant_id, row.id, found.rollout)
            else:
                a.rollout = found.rollout.get(
                    a.aws_account_id,
                    "AWS has not started adding the role to this account yet.",
                )
    if not any(a.access for a in checked):
        return ScanStarted(status="skipped", accounts=checked)

    if get_settings().jobs_mode == "inline":
        from cloudoptics.analysis.engine import run_analysis
        from cloudoptics.metrics.puller import pull_connection

        result = await scan_connection(access.tenant_id, connection_id)
        if result in ("succeeded", "partial"):
            await pull_connection(access.tenant_id, connection_id)
            await run_analysis(access.tenant_id)
        return ScanStarted(status=result, accounts=checked)

    from cloudoptics.inventory.jobs import defer_scan
    from cloudoptics.inventory.scanner import queue_run
    from cloudoptics.platform.jobs import get_job_app

    # Show the access straight away; the scan on the worker confirms it and adds resources.
    for a in checked:
        if a.aws_account_id in found.unchecked:
            continue  # AWS did not answer: keep what the last check stored
        await session.execute(
            text(
                "UPDATE cloud_account SET resource_access = :access WHERE connection_id = :c "
                "AND provider_account_id = :a"
            ),
            {"access": a.access, "c": connection_id, "a": a.aws_account_id},
        )
    # The Connections page shows it as running from now until the worker finishes it.
    await queue_run(session, access.tenant_id, connection_id, len(account_ids))
    await defer_scan(get_job_app(), str(access.tenant_id), str(connection_id))
    response.status_code = status.HTTP_202_ACCEPTED
    return ScanStarted(status="queued", accounts=checked)


async def _usable(session: Session, connection_id: uuid.UUID) -> Any:
    row = await _load(session, connection_id)
    if row.status not in accounts.USABLE:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Check the billing connection first: resources are scanned for working connections.",
        )
    return row


async def _scan_provider(
    row: Any, response: Response, access: AdminAccess, session: Session
) -> ScanStarted:
    """Another cloud's scan through its plug-in (ADR-018): no AWS role check; the access
    shown is what the plug-in's last scan recorded per account."""
    plugin = providers.find(row.provider)
    if plugin is None or plugin.inventory is None:
        return ScanStarted(status="skipped", accounts=[])
    if get_settings().jobs_mode == "inline":
        from cloudoptics.analysis.engine import run_analysis

        result = await plugin.inventory.scan(access.tenant_id, row.id)
        if result in ("succeeded", "partial"):
            if plugin.metrics is not None:
                await plugin.metrics.pull(access.tenant_id, row.id)
            await run_analysis(access.tenant_id)
        listed = await session.execute(
            text(
                "SELECT provider_account_id, resource_access FROM cloud_account "
                "WHERE connection_id = :c AND account_type = 'member' ORDER BY 1"
            ),
            {"c": row.id},
        )
        return ScanStarted(
            status=result if result in ("succeeded", "partial") else "skipped",
            accounts=[
                AccountAccess(aws_account_id=a, access=ok, error=None if ok else "AccessDenied")
                for a, ok in listed
            ],
        )
    from cloudoptics.inventory.jobs import defer_scan
    from cloudoptics.platform.jobs import get_job_app

    await defer_scan(get_job_app(), str(access.tenant_id), str(row.id))
    response.status_code = status.HTTP_202_ACCEPTED
    return ScanStarted(status="queued", accounts=[])


def _member_rollout(
    factory: Any, role_arn: str, external_id: str, tenant_id: uuid.UUID
) -> dict[str, str] | str:
    try:
        payer = factory.assume(
            role_arn, external_id, aws.session_name(tenant_id, "rollout"), config=aws.CHECK_CONFIG
        )
    except Exception as exc:  # the billing check reports role problems; this is only a hint
        return type(exc).__name__
    return aws.member_rollout(payer, aws.CHECK_CONFIG)


async def _rollout_problem(
    session: Any, tenant_id: uuid.UUID, connection_id: uuid.UUID, code: str
) -> str:
    """Why the rollout cannot be read, with the stack's own last failure when it sent one."""
    last = (
        await session.execute(
            text(
                "SELECT after->>'reason' FROM audit_log WHERE tenant_id = :t AND action = "
                "'connection.member_rollout_failed' AND target_id = :c ORDER BY id DESC LIMIT 1"
            ),
            {"t": tenant_id, "c": str(connection_id)},
        )
    ).scalar_one_or_none()
    if code == "StackSetNotFoundException":
        words = "AWS has not set up the rollout to member accounts."
    else:
        words = f"Cloudoptics could not read the rollout to member accounts ({code})."
    if last:
        words += f" The stack's last try said: {last}"
    return words


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(
    connection_id: uuid.UUID, request: Request, access: AdminAccess, session: Session
) -> Response:
    row = await _load(session, connection_id)
    actor = user_actor(request, access.user.id)
    if row.credential_type == "oauth" and row.status != "disconnected":
        # A DigitalOcean sign-in (ADR-021): revoke the access at DigitalOcean, then the
        # tokens are wiped with every other provider secret (mark_disconnected).
        from cloudoptics.providers.digitalocean.oauth import revoke_stored

        revoked = await revoke_stored(session, access.tenant_id, row)
        await audit.record(
            session,
            tenant_id=access.tenant_id,
            actor=actor,
            action="connection.token_revoked",
            target_type="cloud_connection",
            target_id=str(connection_id),
            after={"provider": row.provider, "revoked": bool(revoked)},
        )
    await mark_disconnected(session, access.tenant_id, connection_id, row.status, actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class CloudAccount(ApiModel):
    connection_id: uuid.UUID
    aws_account_id: str
    name: str | None
    account_type: Literal["management", "member", "standalone"]
    org_status: str | None
    org_seen_at: datetime | None
    resource_access: bool
    has_cost_data: bool
    provider: ProviderName = "aws"


class AccountCoverage(ApiModel):
    accounts: int
    with_cost_data: int
    with_resource_access: int


class AccountList(ApiModel):
    """``coverage`` counts accounts still in the organization (US-1.3: "12 of 15")."""

    coverage: AccountCoverage
    accounts: list[CloudAccount]


@accounts_router.get("", response_model=AccountList)
async def list_cloud_accounts(access: ViewerAccess, session: Session) -> AccountList:
    rows, coverage = await accounts.list_accounts(session, datetime.now(UTC).date())
    return AccountList(
        coverage=AccountCoverage.model_validate(coverage),
        accounts=[CloudAccount.model_validate(r) for r in rows],
    )
