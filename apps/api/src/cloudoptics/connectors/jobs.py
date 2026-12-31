"""Background jobs for connections (ADR-003). Per-connection work goes to the connection's
provider plug-in (ADR-018); a provider without the capability is skipped (``UNSUPPORTED``)."""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from datetime import timedelta
from typing import Any, TypedDict

import procrastinate
from procrastinate.exceptions import AlreadyEnqueued
from procrastinate.types import JSONValue
from sqlalchemy import text

from cloudoptics.audit.log import Actor
from cloudoptics.connectors import ourside
from cloudoptics.connectors.accounts import USABLE
from cloudoptics.connectors.service import check_stack_removed
from cloudoptics.platform.db import get_sessionmaker, scheduler_scope, scope
from cloudoptics.platform.jobs import defer_once, defer_task
from cloudoptics.platform.settings import get_settings
from cloudoptics.providers import capability_for
from cloudoptics.providers.base import ValidationOutcome

blueprint = procrastinate.Blueprint()

DISCOVER_TASK = "connectors:accounts.discover"


async def defer_discovery(app: procrastinate.App, tenant_id: str, connection_id: str) -> None:
    await defer_once(
        app,
        DISCOVER_TASK,
        f"accounts:{connection_id}",
        tenant_id=tenant_id,
        connection_id=connection_id,
    )


UNSUPPORTED = "unsupported"


async def _validate(tenant_id: str, connection_id: str) -> ValidationOutcome | str | None:
    """None when the connection was disconnected after the job was queued: nothing runs.
    ``UNSUPPORTED`` when its provider has no ``connect`` capability."""
    tid, cid = uuid.UUID(tenant_id), uuid.UUID(connection_id)
    connect = await capability_for(tid, cid, "connect")
    if connect is None:
        return UNSUPPORTED
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=tid)
        result = await connect.validate(
            session, tenant_id=tid, connection_id=cid, actor=Actor(type="system")
        )
    if result is not None and result.health_worsened:
        from cloudoptics.notifications.jobs import defer_connection_alert
        from cloudoptics.platform.jobs import get_job_app

        await defer_connection_alert(get_job_app(), tenant_id, connection_id)
    return result


#: A queued check that decided nothing gives the connection its status back: what it was
#: when last checked, or pending if it never was. Every provider stores the status it found
#: as ``health`` too.
GIVE_STATUS_BACK = text(
    "UPDATE cloud_connection SET status = COALESCE(health, 'pending') "
    "WHERE id = :c AND status = 'validating'"
)


VALIDATE_TASK = "connectors:connection.validate"

#: What a queued check is checked against when it runs: the connection's status and its
#: stored External ID, whose tag the job carries (``stored_tag``).
QUEUED_FOR = text("SELECT provider, status, external_id_enc FROM cloud_connection WHERE id = :c")


def stored_tag(provider: str, external_id_enc: bytes | None) -> str | None:
    """Names the External ID a check of an AWS connection is queued for, without revealing it:
    64 bits of a hash of its stored ciphertext (AES-GCM under a random nonce, so the hash says
    nothing about the ID). Job arguments are stored in the queue and logged, so the ID itself
    never goes there. A reconnect stores a new External ID; the same ID's ciphertext changes
    only once, when a secret from before KMS is rewritten under KMS (ADR-029 §8). None for the
    other clouds, whose checks carry no tag (DigitalOcean's column holds its API token, which
    every token refresh rewrites).

    Not ``service.secret_tag``, which hashes the decrypted ID so that re-encryption keeps it:
    that needs the data key, and the 6-hourly run would then call KMS for every workspace
    before queueing anything. This one is computed from the row alone; its cost is the one
    skip at re-encryption (ADR-029 §8)."""
    if provider != "aws" or external_id_enc is None:
        return None
    return hashlib.sha256(bytes(external_id_enc)).hexdigest()[:16]


class TagArg(TypedDict, total=False):
    tag: str


def tag_arg(tag: str | None) -> TagArg:
    """The ``tag`` argument of a check's job, left out when there is none (as before)."""
    return {} if tag is None else {"tag": tag}


async def _queued_before_a_reconnect(tenant_id: str, connection_id: str, tag: str | None) -> Any:
    """The connection's row when the job was queued for another External ID (an admin
    reconnected the account meanwhile), else None. A job with no tag
    (queued before 3a-HOLD-3b, or for another cloud) runs as before."""
    if tag is None:
        return None
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant_id))
        row = (await session.execute(QUEUED_FOR, {"c": uuid.UUID(connection_id)})).one_or_none()
    if row is None or stored_tag(row.provider, row.external_id_enc) == tag:
        return None
    return row


async def defer_validation(
    app: procrastinate.App,
    tenant_id: str,
    connection_id: str,
    tag: str | None,
    *,
    delay_seconds: int = 0,
) -> None:
    """Queue the validation of the External ID ``tag`` names, under the queueing lock
    ``validate:<id>``: while one waits in todo, another request is folded into it ("a single
    job in todo status"; deferring again raises AlreadyEnqueued). ``delay_seconds`` holds it
    back (a stack's new role may take a moment to reach STS)."""
    task = app.configure_task(
        VALIDATE_TASK,
        queueing_lock=f"validate:{connection_id}",
        schedule_in={"seconds": delay_seconds} if delay_seconds else None,
    )
    with contextlib.suppress(AlreadyEnqueued):  # one queued validation is enough
        await defer_task(
            app, task, tenant_id=tenant_id, connection_id=connection_id, **tag_arg(tag)
        )


#: A validation that decided nothing is tried again after 33, 39, 57 and 111 s (Procrastinate's
#: RetryStrategy: ``wait + exponential_wait ** (attempts + 1)`` before each retry): five
#: attempts over about four minutes, so a throttled minute or a short fault on our side does
#: not use them all up. No wait is long, since a retry waiting in todo holds the queueing lock
#: (``validate:<id>``): an admin's "Check again" meanwhile queues nothing (ADR-029 §8).
VALIDATE_RETRY = procrastinate.RetryStrategy(max_attempts=4, wait=30, exponential_wait=3)


@blueprint.task(name="connection.validate", queue="connections", retry=VALIDATE_RETRY)
async def validate_connection(tenant_id: str, connection_id: str, tag: str | None = None) -> str:
    """``tag``: the External ID the validation was queued for (``stored_tag``)."""
    reconnected = await _queued_before_a_reconnect(tenant_id, connection_id, tag)
    if reconnected is not None:
        # The old External ID: the old role refuses the new one, which says nothing about the
        # new stack, so nothing is checked or stored. A check asked for since (the new stack's
        # callback, "Check again") found this job holding the queueing lock and queued nothing
        # but "validating": it is queued now, for the new ID, after the new role's delay.
        if reconnected.status == "validating":
            from cloudoptics.connectors.access import NEW_ROLE_DELAY_SECONDS
            from cloudoptics.platform.jobs import get_job_app

            await defer_validation(
                get_job_app(),
                tenant_id,
                connection_id,
                stored_tag(reconnected.provider, reconnected.external_id_enc),
                delay_seconds=NEW_ROLE_DELAY_SECONDS,
            )
        return "skipped"
    try:
        result = await _validate(tenant_id, connection_id)
    except Exception as exc:
        # Nothing was decided (AWS gave no answer, KMS failed): the check's transaction rolled
        # back, so the "validating" the route set is undone too. The job is retried within its
        # bounds. A check stopped at its deadline (a cancellation, not an Exception) is left
        # validating: the 6-hourly run takes it up once no job holds its lock (``OWED``).
        # Our own access refused is recorded for the staff alert (never raises; RB-34).
        await ourside.note(exc)
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=uuid.UUID(tenant_id))
            await session.execute(GIVE_STATUS_BACK, {"c": uuid.UUID(connection_id)})
        raise
    if result is None:
        # Nothing stored: the connection was disconnected meanwhile, or no longer holds the
        # ciphertext the check used (``service._store_result``). One still validating gets its
        # status back, as above, so "Check again" says it could not check.
        cid = uuid.UUID(connection_id)
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=uuid.UUID(tenant_id))
            await session.execute(GIVE_STATUS_BACK, {"c": cid})
            row = (await session.execute(QUEUED_FOR, {"c": cid})).one_or_none()
        return "disconnected" if row is None or row.status == "disconnected" else "superseded"
    if isinstance(result, str):
        return result
    if result.status != "failed":
        from cloudoptics.ingestion.jobs import defer_ingest, defer_snapshot
        from cloudoptics.platform.jobs import get_job_app

        app = get_job_app()
        # Provisional costs now; the export is loaded straight away rather than at the next poll.
        await defer_snapshot(app, tenant_id, connection_id)
        if result.has_billing_export:
            await defer_ingest(app, tenant_id, connection_id)
        # Discovery runs first so the inventory scan it queues covers every member account.
        await defer_discovery(app, tenant_id, connection_id)
        if get_settings().guardrail_check:  # PRD v2 GRD AC1: checked on connect, then daily
            from cloudoptics.guardrails.jobs import defer_check

            await defer_check(app, tenant_id, connection_id)
    return result.status


CHECK_TASK = "connectors:connection.check"


#: The 6-hourly check is tried once more, two minutes later rather than at once.
CHECK_RETRY = procrastinate.RetryStrategy(max_attempts=1, wait=120)


@blueprint.task(name="connection.check", queue="connections", retry=CHECK_RETRY)
async def check_connection(tenant_id: str, connection_id: str, tag: str | None = None) -> str:
    """A scheduled health check: validation only, without the follow-up loads. A check queued
    for the External ID before a reconnect (``tag``) does nothing: no new one is queued for a
    reconnected connection, which has no health until its new stack's validation."""
    if await _queued_before_a_reconnect(tenant_id, connection_id, tag) is not None:
        return "skipped"
    try:
        result = await _validate(tenant_id, connection_id)
    except Exception as exc:
        # Our own access refused is recorded for the staff alert (never raises; RB-34); the
        # check fails as before and is tried again two minutes later.
        await ourside.note(exc)
        raise
    if result is None:
        return "disconnected"
    return result if isinstance(result, str) else result.status


REMOVAL_TASK = "connectors:connection.verify_removed"
# When the stack reports its deletion, its roles are still there (CloudFormation deletes the
# setup step before the roles it depends on), so the role is checked after these delays.
REMOVAL_CHECK_DELAYS = (timedelta(minutes=5), timedelta(minutes=25))


async def defer_removal_check(
    app: procrastinate.App,
    tenant_id: str,
    connection_id: str,
    stack_name: str,
    tag: str,
    *,
    attempt: int,
) -> None:
    delay = REMOVAL_CHECK_DELAYS[attempt - 1]
    task = app.configure_task(
        REMOVAL_TASK,
        queueing_lock=f"removed:{connection_id}",
        schedule_in={"seconds": int(delay.total_seconds())},
    )
    kwargs: dict[str, JSONValue] = {
        "tenant_id": tenant_id,
        "connection_id": connection_id,
        "stack_name": stack_name,
        "tag": tag,
        "attempt": attempt,
    }
    with contextlib.suppress(AlreadyEnqueued):  # one queued check is enough
        await defer_task(app, task, **kwargs)


@blueprint.task(name="connection.verify_removed", queue="connections", retry=3)
async def verify_removed(
    tenant_id: str, connection_id: str, stack_name: str, tag: str, attempt: int = 1
) -> str:
    """The stack reported its deletion: disconnect if the role can no longer be assumed.

    A role that still works is checked once more later (a stack delete can be slow); if it
    still works then, the report is ignored and the audit log says so.
    """
    final = attempt >= len(REMOVAL_CHECK_DELAYS)
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant_id))
        outcome, code = await check_stack_removed(
            session,
            tenant_id=uuid.UUID(tenant_id),
            connection_id=uuid.UUID(connection_id),
            stack_name=stack_name,
            tag=tag,
            final=final,
        )
    if outcome == "unknown":
        raise RemovalCheckError(code or "unknown")  # retried by the queue
    if outcome == "kept" and not final:
        from cloudoptics.platform.jobs import get_job_app

        await defer_removal_check(
            get_job_app(), tenant_id, connection_id, stack_name, tag, attempt=attempt + 1
        )
    return outcome


class RemovalCheckError(RuntimeError):
    """AWS answered with something other than 'role gone' or 'role works'."""


#: A new AWS connection whose every check got no answer (ADR-029 §8): its stack has reported
#: (the version from its callback, or a stack change waiting for its check), it was never
#: validated, and it was made more than 30 minutes ago, past its queued validation's retries.
#: The onboarding and invite pages show it as still running, with no "Check again". One whose
#: stack never reported is left alone: nothing can be checked there yet.
STRANDED = text(
    "SELECT tenant_id, id, provider, external_id_enc FROM cloud_connection "
    "WHERE provider = 'aws' AND status = 'pending' "
    "AND health IS NULL AND (stack_version IS NOT NULL OR pending_stack IS NOT NULL) "
    "AND created_at < now() - interval '30 minutes'"
)

#: A check someone asked for (status 'validating') that no job will finish: its last attempt
#: was stopped at the job deadline or failed by stall recovery (neither gives the status
#: back), it never ran its body (a worker still on the previous release during a deploy), or
#: an old job read the status just before the request that asked for it committed
#: (3a-HOLD-3b). Only while no validation waits or runs under its queueing lock: one that is
#: running is inside its deadline and gives the status back itself, so a check is never
#: queued beside one still running. Every cloud.
OWED = text(
    "SELECT c.tenant_id, c.id, c.provider, c.external_id_enc FROM cloud_connection c "
    "WHERE c.status = 'validating' AND NOT EXISTS (SELECT 1 FROM procrastinate_jobs j "
    "WHERE j.queueing_lock = 'validate:' || c.id::text AND j.status IN ('todo', 'doing'))"
)


@blueprint.periodic(cron="17 */6 * * *")
@blueprint.task(name="connections.health", queue="connections", queueing_lock="connections.health")
async def health_check(timestamp: int) -> int:
    """Every 6 hours: re-check every connection that has been validated (FR-CON-09), so a
    broken role or export is noticed and its admins are told; validate again a new
    connection left without an answer (``STRANDED``), and one left validating with no job to
    finish it (``OWED``)."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (
            await session.execute(
                text(
                    "SELECT tenant_id, id, provider, external_id_enc FROM cloud_connection "
                    "WHERE health IS NOT NULL AND status NOT IN ('disconnected', 'validating')"
                )
            )
        ).all()
        stranded = (await session.execute(STRANDED)).all()
        owed = (await session.execute(OWED)).all()
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    # Each job carries the tag of the External ID it is for (``stored_tag``).
    for tenant_id, connection_id, provider, secret in rows:
        await defer_once(
            app,
            CHECK_TASK,
            f"check:{connection_id}",
            tenant_id=str(tenant_id),
            connection_id=str(connection_id),
            **tag_arg(stored_tag(provider, secret)),
        )
    for tenant_id, connection_id, provider, secret in [*stranded, *owed]:
        # The validation a first check queues (with its follow-ups), under its queueing lock:
        # nothing more while one is still queued.
        await defer_once(
            app,
            VALIDATE_TASK,
            f"validate:{connection_id}",
            tenant_id=str(tenant_id),
            connection_id=str(connection_id),
            **tag_arg(stored_tag(provider, secret)),
        )
    return len(rows) + len(stranded) + len(owed)


REFRESH_TASK = "connectors:connection.refresh_token"


@blueprint.task(name="connection.refresh_token", queue="connections", retry=3)
async def refresh_token(tenant_id: str, connection_id: str) -> str:
    """Renew a DigitalOcean sign-in's tokens (ADR-021). Safe to run twice at once: the
    connection row is locked for the exchange, and the second run finds it fresh."""
    from cloudoptics.providers.digitalocean.oauth import refresh_connection

    return await refresh_connection(uuid.UUID(tenant_id), uuid.UUID(connection_id))


@blueprint.periodic(cron="29 * * * *")
@blueprint.task(
    name="connections.refresh_tokens", queue="connections", queueing_lock="connections.refresh"
)
async def refresh_tokens(timestamp: int) -> int:
    """Hourly: queue a renewal for each signed-in connection whose access token expires
    within ``do_oauth_refresh_days`` (30-day tokens, so about once every 23 days each)."""
    from cloudoptics.platform.jobs import get_job_app
    from cloudoptics.platform.settings import get_settings
    from cloudoptics.providers.digitalocean.oauth import DUE_CONNECTIONS

    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (
            await session.execute(DUE_CONNECTIONS, {"d": get_settings().do_oauth_refresh_days})
        ).all()
    app = get_job_app()
    for tenant_id, connection_id in rows:
        await defer_once(
            app,
            REFRESH_TASK,
            f"refresh:{connection_id}",
            tenant_id=str(tenant_id),
            connection_id=str(connection_id),
        )
    return len(rows)


@blueprint.task(name="accounts.discover", queue="connections", retry=2)
async def discover(tenant_id: str, connection_id: str) -> str:
    accounts = await capability_for(tenant_id, connection_id, "accounts")
    status = (
        UNSUPPORTED
        if accounts is None
        else await accounts.discover(uuid.UUID(tenant_id), uuid.UUID(connection_id))
    )
    from cloudoptics.inventory.jobs import defer_scan
    from cloudoptics.platform.jobs import get_job_app

    await defer_scan(get_job_app(), tenant_id, connection_id)
    return status


@blueprint.periodic(cron="23 */12 * * *")
@blueprint.task(name="accounts.poll", queue="connections", queueing_lock="accounts.poll")
async def poll_accounts(timestamp: int) -> int:
    """Every 12 hours: rediscover the accounts of each management connection."""
    async with get_sessionmaker()() as session, session.begin():
        await scheduler_scope(session)
        rows = (
            await session.execute(
                text(
                    "SELECT tenant_id, id FROM cloud_connection WHERE status = ANY(:ok) "
                    "AND account_type = 'management'"
                ),
                {"ok": list(USABLE)},
            )
        ).all()
    from cloudoptics.platform.jobs import get_job_app

    app = get_job_app()
    for tenant_id, connection_id in rows:
        await defer_discovery(app, str(tenant_id), str(connection_id))
    return len(rows)


@blueprint.periodic(cron="53 * * * *")
@blueprint.task(name="secrets.reencrypt", queue="connections", queueing_lock="secrets.reencrypt")
async def reencrypt_secrets(timestamp: int) -> str:
    """Hourly: rewrite External IDs stored before KMS under KMS data keys (ADR-007). Does
    nothing until a KMS key is configured, and nothing once every secret is rewritten."""
    from cloudoptics.connectors.crypto import KmsEnvelopeEncryptor, get_encryptor
    from cloudoptics.connectors.reencrypt import reencrypt_all

    if not isinstance(get_encryptor(), KmsEnvelopeEncryptor):
        return "kms not configured"
    report = await reencrypt_all()
    return f"{report.connections} connections, {report.links} links, {report.failed} failed"


@blueprint.periodic(cron="*/15 * * * *")
@blueprint.task(
    name="connect_invites.sweep", queue="connections", queueing_lock="connect_invites.sweep"
)
async def sweep_connect_invites(timestamp: int) -> int:
    """Every 15 minutes: tell senders when their cloud admin connected, or when a "send to my
    cloud admin" link expired unused (ADR-022)."""
    from cloudoptics.connectors.handoff import sweep

    return await sweep()


@blueprint.periodic(cron="*/5 * * * *")
@blueprint.task(name="signin.purge", queue="connections", queueing_lock="signin.purge")
async def purge_signins(timestamp: int) -> int:
    """Every 5 minutes: an Azure sign-in session past its 15 minutes loses its encrypted
    token in every workspace, and day-old sign-in rows go (ADR-020). Requests purge their own
    workspace too; this catches the ones nobody came back to."""
    from cloudoptics.providers.azure.signin import purge_all

    return await purge_all()
