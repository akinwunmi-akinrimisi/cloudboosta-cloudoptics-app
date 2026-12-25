"""Deleting a person's account (ADR-027 §4; UK GDPR Art 17, decision R5).

``DELETE /v1/me`` (the person, after typing their email) and the retention purge of idle
accounts (``cloudoptics.privacy.retention``) both end in the same erasure:

1. In each workspace the person belongs to: the last-admin rule (a workspace keeps an admin
   unless its deletion is already scheduled; otherwise ``409 last_admin`` and nothing
   changes), then their exports there are deleted (only they could download them), their
   membership is removed and ``member.left`` is written to that workspace's audit log.
2. ``app_user_erase_self()`` (migration 0079) turns the account into a tombstone: the email
   becomes ``deleted+<id>@deleted.invalid``, the name is removed, the sign-in ID becomes
   ``deleted|<id>``, and the invitations they accepted or that were addressed to them
   (workspace and cloud-connect invitations) are deleted. The row and its ID stay, because
   audit entries (hash-chained, ADR-015) and other records name it; they now lead to no one.
   An HMAC of the old sign-in ID stays too, so the account's tokens are refused
   (``app_user_sign_in``): all of them while the sign-in's deletion at the provider is pending,
   then those whose session began before the provider confirmed it, or less than 5 minutes
   after (clock skew; a refresh does not move a session's ``auth_time``, WorkOS AuthKit
   sessions). ``account.deleted`` is written to the platform audit log. The deletion's own
   entries (``member.left`` and ``account.deleted``) record no IP address or browser.
3. In the same transaction, an outbox row (``account_provider_outbox``) queues the deletion of
   their sign-in at WorkOS (``DELETE /user_management/users/{id}``, documented as permanent).
   After the commit a job (``privacy:account.sign_in_delete``) makes that call with no
   transaction open and no lock held: success or 404 (already gone) removes the row, records
   the confirmation (``sign_in_deleted_at``) and writes ``account.sign_in_deleted``; anything
   else leaves the row for a later try, with backoff. A sweep every 10 minutes queues every
   row that is due (after a failure, or after a crash between the commit and the job).
   Without the WorkOS API (local sign-in, another OIDC provider, no API key) the row stays,
   marked ``owner_step``, and is tried again weekly: an owner removes the sign-in in that
   provider's console, then confirms (``confirm_sign_in_removed``, run with
   ``python -m cloudoptics.identity.account_cli sign-in-removed <outbox-id>``).

Once the provider confirmed the deletion longer ago than the ``sign_in_hashes`` period, the
retention purge removes the HMAC as well. Signing in again later with a new session creates a
new, empty account.

Staff can erase the account of a person who cannot sign in, at their verified request, once
they belong to no workspace: ``erase_on_request`` (``python -m
cloudoptics.identity.account_cli erase <user-id>``, docs/11g RB-14).
"""

from __future__ import annotations

import contextlib
import logging
import re
import uuid
from typing import Literal

import httpx
import procrastinate
from fastapi import Request, status
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.identity.auth import ProviderError, WorkOSVerifier, get_verifier
from cloudoptics.identity.deps import CurrentUser
from cloudoptics.platform import keys
from cloudoptics.platform.api import ApiProblem
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

ProviderOutcome = Literal["deleted", "already_gone", "owner_step", "not_applicable"]

# WorkOS user ids (``user_01E4ZCR3C56J083X43JQXF3JK5``): checked before they go in a URL path.
WORKOS_USER_ID = re.compile(r"user_[A-Za-z0-9]{1,64}")

MEMBERSHIPS = text(
    "SELECT m.tenant_id, m.role, t.name FROM membership m JOIN tenant t ON t.id = m.tenant_id "
    "WHERE m.user_id = :u ORDER BY m.tenant_id"
)
LOCK_ROLES = text("SELECT user_id, role FROM membership WHERE tenant_id = :t FOR UPDATE")
DELETION_SCHEDULED = text(
    "SELECT 1 FROM data_deletion WHERE tenant_id = :t AND kind = 'tenant' AND status = 'scheduled'"
)
DELETE_OWN_EXPORTS = text("DELETE FROM export_job WHERE tenant_id = :t AND requested_by = :u")
DELETE_MEMBERSHIP = text("DELETE FROM membership WHERE tenant_id = :t AND user_id = :u")
ERASE_SELF = text("SELECT app_user_erase_self(:h)")
# The person's own row, in the mode the tombstone takes (it changes the sign-in ID and the
# email, so ``FOR UPDATE``: PostgreSQL 16, explicit locking 13.3.2).
LOCK_SELF = text("SELECT 1 FROM app_user WHERE id = :u FOR UPDATE")
ERASE_IDLE = text("SELECT retention_erase_account(:u, :keep, :h)")
DUE = text("SELECT account_provider_due(:n) AS id")
CLAIM = text("SELECT user_id, subject FROM account_provider_claim(:id)")
SETTLE = text("SELECT account_provider_settle(:id, :done, :error)")
READ_SUBJECT = text("SELECT auth_subject FROM app_user WHERE id = :u AND deleted_at IS NULL")
# The outbox's mark for a sign-in only an owner can remove (migration 0079 OWNER_STEP).
OWNER_STEP: ProviderOutcome = "owner_step"
SIGN_IN_TASK = "privacy:account.sign_in_delete"
# Seconds the first try waits after the request, so the erasure has committed (the sweep
# catches any row whose commit took longer, or whose job was never queued).
FIRST_TRY_SECONDS = 10

LAST_ADMIN_TITLE = (
    "You are the only admin of {names}. Make another member an admin, or delete the "
    "workspace, before you delete your account."
)

_http: httpx.AsyncClient | None = None


def set_http_client(client: httpx.AsyncClient | None) -> None:
    """Tests point the WorkOS calls at a fake."""
    global _http
    _http = client


async def delete_at_provider(subject: str) -> ProviderOutcome:
    """Delete the person's sign-in at WorkOS. Raises ``ProviderError`` when WorkOS answers
    anything but success or 404 (already gone) (WorkOS User Management API, "Delete a user")."""
    settings = get_settings()
    if settings.auth_mode == "dev":
        return "not_applicable"  # local tokens: there is no provider account
    user_id = subject.removeprefix("workos|")
    if (
        not subject.startswith("workos|")
        or not WORKOS_USER_ID.fullmatch(user_id)
        or not (settings.workos_client_id and settings.workos_api_key)
    ):
        return "owner_step"
    client = _http or httpx.AsyncClient(timeout=10)
    try:
        res = await client.delete(
            f"{settings.workos_api_base.rstrip('/')}/user_management/users/{user_id}",
            headers={"Authorization": f"Bearer {settings.workos_api_key}"},
        )
    except httpx.HTTPError as exc:
        raise ProviderError(f"WorkOS user deletion failed: {type(exc).__name__}") from exc
    finally:
        if _http is None:
            await client.aclose()
    verifier = get_verifier()
    if isinstance(verifier, WorkOSVerifier):
        verifier.forget(user_id)
    if res.status_code == 404:
        return "already_gone"
    if 200 <= res.status_code < 300:
        return "deleted"
    raise ProviderError(f"WorkOS user deletion returned {res.status_code}")


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


async def delete_own_account(request: Request, user: CurrentUser, session: AsyncSession) -> None:
    """Steps 1-3 of the module docstring, in the request's transaction.

    The person's row is locked first, before any audit entry. Their other requests lock it
    (the day's ``last_seen_at``, a changed sign-in, a foreign key check) before writing audit
    entries, which take the workspace's chain lock (``audit.record``). Writing ``member.left``
    first and locking the row in the tombstone afterwards was the opposite order, and
    PostgreSQL aborted one of the two (40P01; review of PR #200). Locking in the tombstone's
    own mode (``FOR UPDATE``) means the erasure never has to strengthen its lock later, which
    a foreign key check's ``FOR KEY SHARE`` would block."""
    await scope(session, user_id=user.id)
    await session.execute(LOCK_SELF, {"u": user.id})
    memberships = (await session.execute(MEMBERSHIPS, {"u": user.id})).all()
    blocked: list[str] = []
    for m in memberships:
        await scope(session, user_id=user.id, tenant_id=m.tenant_id)
        rows = (await session.execute(LOCK_ROLES, {"t": m.tenant_id})).all()
        roles: dict[uuid.UUID, str] = {r.user_id: r.role for r in rows}
        other_admins = [u for u, r in roles.items() if r == "admin" and u != user.id]
        if roles.get(user.id) != "admin" or other_admins:
            continue
        if (await session.execute(DELETION_SCHEDULED, {"t": m.tenant_id})).first() is None:
            blocked.append(m.name)
    if blocked:
        raise ApiProblem(
            status.HTTP_409_CONFLICT, "last_admin", LAST_ADMIN_TITLE.format(names=_names(blocked))
        )
    # The deletion's own entries keep no IP address or browser: the person is leaving, and the
    # entries need only say who left and when (UK GDPR Art 5(1)(c)).
    actor = audit.Actor(type="user", id=user.id)
    for m in memberships:
        await scope(session, user_id=user.id, tenant_id=m.tenant_id)
        exports = await session.execute(DELETE_OWN_EXPORTS, {"t": m.tenant_id, "u": user.id})
        await session.execute(DELETE_MEMBERSHIP, {"t": m.tenant_id, "u": user.id})
        await audit.record(
            session,
            tenant_id=m.tenant_id,
            actor=actor,
            action="member.left",
            target_type="user",
            target_id=str(user.id),
            before={"role": m.role},
            after={
                "reason": "account_deleted",
                "exportsDeleted": int(getattr(exports, "rowcount", 0) or 0),
            },
        )
    await scope(session, user_id=user.id)
    params = {"h": keys.subject_hash(user.auth_subject)}
    outbox = (await session.execute(ERASE_SELF, params)).scalar_one()
    if outbox is None:
        raise ApiProblem(status.HTTP_404_NOT_FOUND, "not_found", "Account not found")
    await audit.record(
        session,
        tenant_id=None,
        actor=actor,
        action="account.deleted",
        target_type="user",
        target_id=str(user.id),
        after={"reason": "requested", "workspacesLeft": len(memberships), "signIn": "queued"},
    )
    await queue_sign_in_deletion(outbox)


async def erase_idle(user_id: uuid.UUID, subject: str, keep: list[str]) -> bool:
    """The retention purge's erasure of one idle account (no workspace, no sign-in for the
    ``accounts`` period), re-checked inside its transaction. False if it no longer
    qualifies."""
    async with get_sessionmaker()() as session, session.begin():
        params = {"u": user_id, "keep": keep, "h": keys.subject_hash(subject)}
        outbox = (await session.execute(ERASE_IDLE, params)).scalar_one()
        if outbox is None:
            return False
        await audit.record(
            session,
            tenant_id=None,
            actor=audit.Actor(type="system"),
            action="account.deleted",
            target_type="user",
            target_id=str(user_id),
            after={"reason": "retention", "signIn": "queued"},
        )
    await queue_sign_in_deletion(outbox)
    return True


async def queue_sign_in_deletion(outbox_id: uuid.UUID) -> None:
    """Queue the provider call (queue mode; inline mode has no worker, and the sweep or a
    direct ``delete_sign_in`` call does it), ``FIRST_TRY_SECONDS`` later. ``erase_idle`` and
    ``erase_on_request`` call this after their transaction has committed; ``DELETE /v1/me``
    calls it inside the request's transaction, which commits after it. Either way a job that
    cannot be queued (a full job pool: ``JobQueueBusyError``) does not fail the erasure: the
    outbox row is due once the erasure commits, and ``account.sign_in_sweep`` queues it within
    10 minutes."""
    if get_settings().jobs_mode != "queue":
        return
    from cloudoptics.platform.jobs import get_job_app

    try:
        await defer_sign_in_deletion(get_job_app(), outbox_id, delay=FIRST_TRY_SECONDS)
    except Exception as exc:  # the type and the row's id only (no message: S13)
        log.warning(
            "sign-in deletion %s not queued (%s); the sweep will", outbox_id, type(exc).__name__
        )


async def defer_sign_in_deletion(
    app: procrastinate.App, outbox_id: uuid.UUID, delay: int = 0
) -> None:
    """Queue one try; a second while one waits is a no-op, and tries for a row run one at a
    time (Procrastinate queueing lock and lock). Through ``jobs.defer_task`` like every job
    (ADR-029 §7): the process's open pool, or one shared pool where none is open, and a full
    pool is ``JobQueueBusyError``."""
    from cloudoptics.platform.jobs import defer_task

    lock = f"sign-in:{outbox_id}"
    task = app.configure_task(
        SIGN_IN_TASK, queueing_lock=lock, lock=lock, schedule_in={"seconds": delay}
    )
    with contextlib.suppress(AlreadyEnqueued):
        await defer_task(app, task, outbox_id=str(outbox_id))


async def due_sign_in_deletions(limit: int = 100) -> list[uuid.UUID]:
    async with get_sessionmaker()() as session, session.begin():
        return [r.id for r in await session.execute(DUE, {"n": limit})]


async def delete_sign_in(outbox_id: uuid.UUID) -> ProviderOutcome | None:
    """One try at deleting an erased person's sign-in at the provider. None when the row is
    gone (done before: the job is idempotent). Raises ``ProviderError`` after recording the
    failure, so the job is retried. No transaction is open during the provider call."""
    async with get_sessionmaker()() as session, session.begin():
        row = (await session.execute(CLAIM, {"id": outbox_id})).one_or_none()
    if row is None:
        return None
    try:
        outcome = await delete_at_provider(row.subject)
    except ProviderError as exc:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(SETTLE, {"id": outbox_id, "done": False, "error": str(exc)})
        log.warning(
            "account %s: sign-in not deleted at the provider yet (%s)",
            row.user_id,
            type(exc).__name__,
        )
        raise
    if outcome == OWNER_STEP:
        # Not done: the row is the only record of which provider user to delete. It waits for
        # an owner (confirm_sign_in_removed), and is tried again in a week in case the API key
        # has been set meanwhile.
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(SETTLE, {"id": outbox_id, "done": False, "error": OWNER_STEP})
        log.warning("account %s: the sign-in needs an owner to remove it", row.user_id)
        return outcome
    await _settled(outbox_id, audit.Actor(type="system"), outcome)
    return outcome


async def _settled(
    outbox_id: uuid.UUID, actor: audit.Actor, outcome: ProviderOutcome
) -> uuid.UUID | None:
    """Mark the sign-in deleted (the row goes, ``sign_in_deleted_at`` is set) and write
    ``account.sign_in_deleted``. None when the row was already gone."""
    async with get_sessionmaker()() as session, session.begin():
        user_id = (
            await session.execute(SETTLE, {"id": outbox_id, "done": True, "error": None})
        ).scalar_one()
        if user_id is None:
            return None
        await audit.record(
            session,
            tenant_id=None,
            actor=actor,
            action="account.sign_in_deleted",
            target_type="user",
            target_id=str(user_id),
            after={"signIn": outcome},
        )
    return user_id  # type: ignore[no-any-return]


async def confirm_sign_in_removed(outbox_id: uuid.UUID) -> uuid.UUID | None:
    """An owner removed the sign-in in the provider's console by hand (``owner_step``, or a
    WorkOS user deleted in its dashboard): settle the row as done. Returns the account's id,
    or None when the row was already settled."""
    return await _settled(outbox_id, audit.Actor(type="staff"), OWNER_STEP)


async def erase_on_request(user_id: uuid.UUID) -> uuid.UUID | None:
    """Staff erase the account of a person who cannot sign in, at their verified request
    (docs/11g RB-14), as ``DELETE /v1/me`` would once they belong to no workspace (the
    database refuses while a membership remains). Returns the outbox row's id, or None when
    there is no such live account."""
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, user_id=user_id)
        subject = (await session.execute(READ_SUBJECT, {"u": user_id})).scalar_one_or_none()
        if subject is None:
            return None
        outbox = (
            await session.execute(ERASE_SELF, {"h": keys.subject_hash(str(subject))})
        ).scalar_one()
        await audit.record(
            session,
            tenant_id=None,
            actor=audit.Actor(type="staff"),
            action="account.deleted",
            target_type="user",
            target_id=str(user_id),
            after={"reason": "staff_request", "signIn": "queued"},
        )
    await queue_sign_in_deletion(outbox)
    return outbox  # type: ignore[no-any-return]
