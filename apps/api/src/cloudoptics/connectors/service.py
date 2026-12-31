"""Connection lifecycle: create, validate, disconnect."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from cloudoptics.analytics import funnel
from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.connectors import crypto
from cloudoptics.connectors.aws import SessionFactory, about_us, map_role_arn, session_name
from cloudoptics.connectors.crypto import get_encryptor
from cloudoptics.connectors.validation import (
    Check,
    CouldNotCheck,
    ValidationResult,
    validate_billing_access,
)
from cloudoptics.costmap.access import apply_map_check, check_map_access
from cloudoptics.notifications.alerts import should_alert
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

# Literal statements only; request values are always bound parameters.
SELECT_CONNECTION = text(
    "SELECT id, tenant_id, provider, provider_account_id AS aws_account_id, account_type, "
    "role_arn, stack_name, "
    "create_cur_export, cur_bucket, cur_prefix, cur_region, cur_export_arn, status, "
    "permission_checks, last_error, last_validated_at, created_at, external_id_enc, health, "
    "stack_version, pending_stack, credential_type, token_expires_at, map_access "
    "FROM cloud_connection "
    "WHERE id = :c"
)
LIST_CONNECTIONS = text(
    "SELECT id, tenant_id, provider, provider_account_id AS aws_account_id, account_type, "
    "role_arn, stack_name, "
    "create_cur_export, cur_bucket, cur_prefix, cur_region, cur_export_arn, status, "
    "permission_checks, last_error, last_validated_at, created_at, stack_version, "
    "credential_type, map_access FROM cloud_connection ORDER BY created_at"
)

_session_factory: SessionFactory | None = None


def get_session_factory() -> SessionFactory:
    global _session_factory
    if _session_factory is None:
        settings = get_settings()
        credentials = None
        if settings.uses_roles_anywhere:
            from cloudoptics.connectors.rolesanywhere import RolesAnywhereCredentials

            credentials = RolesAnywhereCredentials(
                certificate=settings.roles_anywhere_certificate,
                private_key=settings.roles_anywhere_private_key.get_secret_value(),
                trust_anchor_arn=settings.roles_anywhere_trust_anchor_arn,
                profile_arn=settings.roles_anywhere_profile_arn,
                role_arn=settings.roles_anywhere_role_arn,
                session_seconds=settings.roles_anywhere_session_seconds,
            )
        _session_factory = SessionFactory(
            broker_role_arn=settings.aws_broker_role_arn or None, credentials=credentials
        )
    return _session_factory


def set_session_factory(factory: Any) -> None:
    """Swap the AWS session factory (tests use fakes)."""
    global _session_factory
    _session_factory = factory


@dataclass(frozen=True)
class ConnectionNotFoundError(Exception):
    connection_id: uuid.UUID


async def get_connection(session: AsyncSession, connection_id: uuid.UUID) -> Any:
    row = (
        await session.execute(
            SELECT_CONNECTION,
            {"c": connection_id},
        )
    ).one_or_none()
    if row is None:
        raise ConnectionNotFoundError(connection_id)
    return row


async def _store_result(
    session: AsyncSession,
    connection_id: uuid.UUID,
    result: ValidationResult,
    verified: bool,
    secret: bytes,
) -> bool:
    """Store a validation result; False when the connection was disconnected meanwhile, or
    holds another External ID than ``secret``, the ciphertext the check used.

    Disconnect is final: a validation that was queued (or running) when an admin or the stack
    disconnected never brings the connection back (security audit run 1, lead 4). A check
    that ran while an admin disconnected and reconnected the account answers for the old
    External ID, so it stores nothing on the reconnected connection (3a-HOLD-3b).
    """
    stored = await session.execute(
        text(
            "UPDATE cloud_connection SET status = :status, health = :status, "
            "permission_checks = CAST(:checks AS jsonb), last_error = CAST(:err AS jsonb), "
            "last_validated_at = now(), cur_bucket = COALESCE(:bucket, cur_bucket), "
            "cur_prefix = COALESCE(:prefix, cur_prefix), "
            "cur_region = COALESCE(:region, cur_region), "
            "cur_export_arn = COALESCE(:export_arn, cur_export_arn), "
            "account_verified_at = CASE WHEN :verified THEN coalesce(account_verified_at, now()) "
            "ELSE account_verified_at END "
            "WHERE id = :c AND status <> 'disconnected' AND external_id_enc = :secret"
        ),
        {
            "status": result.status,
            "checks": json.dumps(result.checks_json()),
            "err": json.dumps(result.error) if result.error else None,
            "bucket": result.cur_bucket,
            "prefix": result.cur_prefix,
            "region": result.cur_region,
            "export_arn": result.cur_export_arn,
            "verified": verified,
            "c": connection_id,
            "secret": secret,
        },
    )
    return bool(getattr(stored, "rowcount", 0))


async def _apply_stack(
    session: AsyncSession, tenant_id: uuid.UUID, conn: Any, stack: dict[str, Any], secret: bytes
) -> bool:
    """The values a stack reported are proven (its role was assumed), so they replace the
    stored ones. False when the connection was disconnected meanwhile, or holds another
    ciphertext than ``secret``, as for the result (``_store_result``)."""
    applied = await session.execute(
        text(
            "UPDATE cloud_connection SET account_type = :type, role_arn = :arn, "
            "stack_name = :stack, stack_version = :version, create_cur_export = true, "
            "cur_bucket = COALESCE(:bucket, cur_bucket), "
            "cur_prefix = COALESCE(:prefix, cur_prefix), pending_stack = NULL "
            "WHERE id = :c AND status <> 'disconnected' AND external_id_enc = :secret"
        ),
        {
            "type": stack["accountType"],
            "arn": stack["roleArn"],
            "stack": stack["stackName"],
            "version": stack["stackVersion"],
            "bucket": stack.get("curBucket"),
            "prefix": stack.get("curPrefix"),
            "c": conn.id,
            "secret": secret,
        },
    )
    if not getattr(applied, "rowcount", 0):
        return False
    if stack["stackName"] != conn.stack_name or stack["roleArn"] != conn.role_arn:
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=Actor(type="system"),
            action="connection.stack_changed",
            target_type="cloud_connection",
            target_id=str(conn.id),
            before={"stack": conn.stack_name},
            after={"stack": stack["stackName"], "version": stack["stackVersion"]},
        )
    return True


async def run_validation(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    actor: Actor,
) -> ValidationResult | None:
    """Validate one connection inside the caller's transaction (tenant scope already set).

    Returns None, without calling AWS, for a disconnected connection, and None, storing
    nothing, when the row no longer holds the ciphertext the check used (``_store_result``).
    When a stack callback reported new values for the connection (``pending_stack``), those
    are checked first. They replace the stored ones only if their role can be assumed;
    otherwise they are dropped and the known-good values are checked instead.
    """
    conn = await get_connection(session, connection_id)
    if conn.status == "disconnected":
        return None
    stack: dict[str, Any] | None = conn.pending_stack
    role_arn = stack["roleArn"] if stack else conn.role_arn
    account_type = stack["accountType"] if stack else conn.account_type
    external_id, upgraded = open_external_id(conn, tenant_id)
    await store_external_id(session, conn, upgraded)
    # The ciphertext this check answers for (``_store_result``).
    secret = bytes(conn.external_id_enc) if upgraded is None else upgraded
    factory = get_session_factory()
    started = datetime.now(UTC)

    def _open() -> Any:
        return factory.assume(role_arn, external_id, session_name(tenant_id, "validate"))

    try:
        result = await run_in_threadpool(
            validate_billing_access,
            _open,
            aws_account_id=conn.aws_account_id,
            account_type=account_type,
            create_cur_export=True if stack else conn.create_cur_export,
        )
    except CouldNotCheck as exc:
        # Nothing learnt about the customer's role (ADR-029 §8): nothing is stored (a pending
        # stack stays pending), no alert goes out, and the caller says so or retries.
        log.error(
            "connection %s of tenant %s not checked: AWS gave no answer at %s (%s)",
            connection_id,
            tenant_id,
            exc.check,
            exc.code,
        )
        raise
    if stack is not None:
        if result.status == "failed":
            # Not proven: keep what works. The audit log says what the stack asked for. As for
            # the result, only while the row holds the ciphertext this check used.
            dropped = await session.execute(
                text(
                    "UPDATE cloud_connection SET pending_stack = NULL "
                    "WHERE id = :c AND external_id_enc = :secret"
                ),
                {"c": connection_id, "secret": secret},
            )
            if not getattr(dropped, "rowcount", 0):
                return None
            await audit.record(
                session,
                tenant_id=tenant_id,
                actor=Actor(type="system"),
                action="connection.stack_change_rejected",
                target_type="cloud_connection",
                target_id=str(connection_id),
                before={"stack": conn.stack_name, "accountType": conn.account_type},
                after={
                    "stack": stack["stackName"],
                    "accountType": stack["accountType"],
                    "reason": (result.error or {}).get("code"),
                },
            )
            return await run_validation(
                session, tenant_id=tenant_id, connection_id=connection_id, actor=actor
            )
        if not await _apply_stack(session, tenant_id, conn, stack, secret):
            return None
    # The optional map role is checked only once the billing role works. Its check is listed
    # with the others but the status above was already decided without it (S4).
    map_check: Check | None = None
    if conn.map_access in ("requested", "on", "lost") and result.status != "failed":

        def _open_map() -> Any:
            return factory.assume(
                map_role_arn(conn.aws_account_id), external_id, session_name(tenant_id, "map")
            )

        map_check = await run_in_threadpool(check_map_access, _open_map)
        result.checks.append(map_check)
    # Assuming the role in the account proves control of it: only now is the account reserved
    # for this workspace (migration 0017).
    verified = any(c.id == "assume_role" and c.status == "ok" for c in result.checks)
    try:
        async with session.begin_nested():
            stored = await _store_result(session, connection_id, result, verified, secret)
    except IntegrityError:
        result = ValidationResult(
            "failed",
            [
                Check(
                    "assume_role",
                    "Assume the Cloudoptics role",
                    "error",
                    "This AWS account is already connected to another Cloudoptics workspace.",
                    "Disconnect it there first, or ask that workspace's admin to invite you.",
                )
            ],
            error={"code": "AccountInUse", "check": "assume_role"},
        )
        stored = await _store_result(session, connection_id, result, False, secret)
    if not stored:
        return None
    if map_check is not None and result.status != "failed":
        await apply_map_check(session, connection_id, map_check, conn.map_access)
    if result.status != "failed":
        await funnel.emit(session, "connected", tenant_id=tenant_id)
        await session.execute(
            text(
                "INSERT INTO cloud_account (id, tenant_id, connection_id, provider, "
                "provider_account_id, account_type) VALUES (:id, :t, :c, :provider, :acct, :type) "
                "ON CONFLICT (tenant_id, provider, provider_account_id) DO NOTHING"
            ),
            {
                "id": uuid7(),
                "t": tenant_id,
                "c": connection_id,
                "provider": conn.provider,
                "acct": conn.aws_account_id,
                "type": account_type,
            },
        )
    await session.execute(
        text(
            "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, status, started_at, "
            "finished_at, error_code, est_customer_api_cost_usd) VALUES (:id, :t, :c, "
            "'connection.validate', :status, :started, now(), :code, :cost)"
        ),
        {
            "id": uuid7(),
            "t": tenant_id,
            "c": connection_id,
            "status": "failed" if result.status == "failed" else "succeeded",
            "started": started,
            "code": (result.error or {}).get("code"),
            "cost": result.est_cost_usd,
        },
    )
    result.health_worsened = should_alert(conn.health, result.status)
    if result.status != conn.status:
        await audit.record(
            session,
            tenant_id=tenant_id,
            actor=actor,
            action="connection.status_changed",
            target_type="cloud_connection",
            target_id=str(connection_id),
            before={"status": conn.status},
            after={"status": result.status},
        )
    return result


async def mark_disconnected(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    previous: str,
    actor: Actor,
) -> None:
    # The account is no longer reserved for this workspace (migration 0017): connecting it
    # again needs a fresh assume_role with the new External ID (audit run 1, lead 10).
    # A stored API token (DigitalOcean, ADR-021) is wiped: nothing can use it again. AWS keeps
    # its External ID, which only works with the customer's role.
    await session.execute(
        text(
            "UPDATE cloud_connection SET status = 'disconnected', health = NULL, "
            "account_verified_at = NULL, pending_stack = NULL, external_id_enc = CASE WHEN "
            "provider = 'aws' THEN external_id_enc END WHERE id = :c"
        ),
        {"c": connection_id},
    )
    # Its open recommendations can no longer be checked or verified.
    await session.execute(
        text(
            "UPDATE recommendation SET status = 'expired' WHERE status IN ('new', 'assigned', "
            "'in_progress') AND (resource_ref IN (SELECT id FROM resource WHERE connection_id = "
            ":c) OR (resource_ref IS NULL AND (provider, provider_account_id) IN (SELECT provider, "
            "provider_account_id FROM cloud_account WHERE connection_id = :c)))"
        ),
        {"c": connection_id},
    )
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="connection.disconnected",
        target_type="cloud_connection",
        target_id=str(connection_id),
        before={"status": previous},
        after={"status": "disconnected"},
    )
    # A Google Cloud connection's own service account is deleted (ADR-019): what the
    # customer shared with it stops working at once.
    from cloudoptics.providers.gcp import identity

    await identity.retire(session, tenant_id, connection_id, actor)


# STS answers AccessDenied when the role is gone or no longer trusts Cloudoptics with this
# External ID; IAM says NoSuchEntity. Not when the AccessDenied is about our own credentials
# (``aws.about_us``: the broker's renewal refused): that is "unknown" (#221 review).
ROLE_GONE = {"AccessDenied", "AccessDeniedException", "NoSuchEntity", "NoSuchEntityException"}
RemovalCheck = Literal["disconnected", "kept", "unknown", "skipped"]


def secret_tag(external_id: str) -> str:
    """Names the External ID a check was queued for without revealing it. A reconnect issues
    a new one, and a check queued before it must not touch the reconnected connection.

    Taken from the External ID itself (256 random bits, so 64 bits of its hash reveal nothing),
    not from its ciphertext: re-encryption under KMS rewrites the ciphertext of the same ID.
    """
    return hashlib.sha256(b"cloudoptics/secret-tag:" + external_id.encode()).hexdigest()[:16]


def _legacy_secret_tag(external_id_enc: bytes) -> str:
    """The tag checks queued before KMS carry: a hash of the version 1 ciphertext."""
    return hashlib.sha256(bytes(external_id_enc)).hexdigest()[:16]


UPGRADE_CONNECTION_SECRET = text(
    "UPDATE cloud_connection SET external_id_enc = :new WHERE id = :c AND external_id_enc = :old"
)


async def read_external_id(
    session: AsyncSession, conn: Any, tenant_id: uuid.UUID, *, waited: bool = False
) -> str:
    """Decrypt a connection's External ID; a ciphertext written before KMS is rewritten under
    KMS in the caller's transaction (lazy re-encryption). The update only applies while the
    row still holds the old ciphertext, so racing readers and reconnects are safe.

    ``waited``: a request, which has fetched the data keys first with nothing held
    (``ready_to_read``), so KMS is not called here; should the cache have lost them since, the
    request's bounded client answers (``crypto.waited``), never the jobs' one."""
    external_id, new = open_external_id(conn, tenant_id, waited=waited)
    await store_external_id(session, conn, new)
    return external_id


#: How many times ``ready_to_read`` waits for KMS for one request at most.
READY_ROUNDS = 2


async def ready_to_read(session: AsyncSession, conn: Any, tenant_id: uuid.UUID) -> Any:
    """Before a request reads ``conn``'s External ID (ADR-029 §8): the data key that decrypts
    it, and for a secret from before KMS the one that rewrites it, fetched with no connection
    held when the caches lack them (``crypto.ready``, which commits the request's transaction
    first: call it before writing or locking anything).

    The row to read it from: ``conn`` itself, or when the connection was given back the row
    read again, since another admin may have reconnected meanwhile (a new External ID, #221
    review). A changed secret may need another data key, so that is fetched the same way, at
    most ``READY_ROUNDS`` waits in all; after that ``read_external_id``'s fallback answers.
    Raises ``ConnectionNotFoundError`` when the row is gone."""
    for _ in range(READY_ROUNDS):
        enc = bytes(conn.external_id_enc)
        encrypting = get_encryptor().needs_upgrade(enc)
        if not await crypto.ready(session, tenant_id, enc, encrypting=encrypting):
            return conn
        conn = await get_connection(session, conn.id)
    return conn


def open_external_id(
    conn: Any, tenant_id: uuid.UUID, *, waited: bool = False
) -> tuple[str, bytes | None]:
    """``read_external_id`` without the database, for a caller that decrypts with no
    connection held (KMS is an outside call, ADR-029 §8; blocking, so run it in a thread):
    the External ID, and its new ciphertext when the stored one predates KMS, else None.
    ``waited``: a person waits for it, so KMS is called with the bounded client."""
    enc = bytes(conn.external_id_enc)
    encryptor = crypto.waited(get_encryptor()) if waited else get_encryptor()
    external_id = encryptor.decrypt(enc, tenant_id)
    if not encryptor.needs_upgrade(enc):
        return external_id, None
    return external_id, encryptor.encrypt(external_id, tenant_id)


async def store_external_id(session: AsyncSession, conn: Any, new: bytes | None) -> None:
    """Store the ciphertext ``open_external_id`` rewrote under KMS, while the row still holds
    the one it was read from."""
    if new is not None:
        await session.execute(
            UPGRADE_CONNECTION_SECRET,
            {"new": new, "old": bytes(conn.external_id_enc), "c": conn.id},
        )


async def check_stack_removed(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    stack_name: str,
    tag: str,
    final: bool,
) -> tuple[RemovalCheck, str | None]:
    """After a stack reported its deletion: disconnect only if Cloudoptics really can no
    longer assume the role. The callback alone proves nothing, since anyone who can read the
    External ID in the customer's account can send it (security audit run 1, leads 1 and 2).

    ``kept`` (the role still works) goes to the audit log when ``final``; ``unknown`` (AWS
    gave another error, or answered about our own credentials, ``aws.about_us``, whatever
    its code) is left to the caller to retry or record. Only a disconnect destroys, so only
    an answer about the customer's role may lead to one.
    """
    conn = await get_connection(session, connection_id)
    if conn.status == "disconnected" or conn.stack_name != stack_name:
        return "skipped", None
    legacy_tag = _legacy_secret_tag(conn.external_id_enc)
    external_id = await read_external_id(session, conn, tenant_id)
    if tag not in (secret_tag(external_id), legacy_tag):
        return "skipped", None
    factory = get_session_factory()

    def _assume() -> tuple[str | None, bool]:
        """AWS's code (None when the role works), and whether it was about our own
        credentials."""
        try:
            factory.assume(conn.role_arn, external_id, session_name(tenant_id, "verify"))
        except ClientError as exc:
            return str(exc.response.get("Error", {}).get("Code", "ClientError")), about_us(exc)
        except BotoCoreError as exc:
            return type(exc).__name__, False
        return None, False

    code, ours = await run_in_threadpool(_assume)
    if code in ROLE_GONE and not ours:
        await mark_disconnected(
            session, tenant_id, connection_id, conn.status, Actor(type="system")
        )
        return "disconnected", code
    if code is not None:
        return "unknown", code
    if final:
        await record_delete_ignored(session, tenant_id, connection_id, "role_still_assumable")
    return "kept", None


async def record_delete_ignored(
    session: AsyncSession, tenant_id: uuid.UUID, connection_id: uuid.UUID, reason: str
) -> None:
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=Actor(type="system"),
        action="connection.delete_ignored",
        target_type="cloud_connection",
        target_id=str(connection_id),
        after={"reason": reason},
    )
