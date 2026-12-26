"""A workspace's Jira tokens: kept encrypted, renewed with rotation (ADR-033 §4).

At rest. Each token is its own ciphertext (``access_enc``, ``refresh_enc``), made by the
connection-secret encryptor (``connectors.crypto``: AES-GCM, KMS envelope in production, bound
to the workspace). Inside the ciphertext the token is wrapped with the connection's id and which
token it is, so a ciphertext copied to another row or column does not open there.

Renewal. Atlassian's refresh tokens rotate: "the refresh token you used for the request is
disabled" once a new one is issued, after a 10-minute reuse interval (OAuth 2.0 (3LO) apps,
"Use a refresh token to get another access token", read 25 Dec 2026). No database connection is
held while Atlassian is asked (ADR-029 §8), so two renewals can run at once: each row carries
``token_version``, and a renewal is stored only over the version it renewed (compare and set).
The loser keeps its own new access token for the call it is making (it is valid) and drops its
refresh token; the stored pair stays the winner's. Within the reuse interval Atlassian answers
both, so neither fails.

A refused renewal means the person must sign in again, and only ``invalid_grant`` says so
(RFC 6749 section 5.2; Atlassian answers 403 ``{"error": "invalid_grant", "error_description":
"Unknown or invalid refresh token."}`` when the grant was revoked or the refresh token expired,
for example after 90 days without use). The row then loses its tokens and becomes
``reconnect``, unless another renewal already stored newer tokens (then those are used).
Nothing goes on with tokens Atlassian refused.

Any other refusal of the token request (``invalid_client``, ``unauthorized_client``, ...) is
about Cloudoptics' own app: a client secret rotated in Atlassian's console before the deploy, a
wrong client id. The customer's grant is not in question, so the tokens stay and the connection
stays usable for a later try; staff are told by a row on the platform audit chain (the staff
console reads it) and a fixed log line with the kind and status only.

No token is logged, returned, put in an exception or written to the audit log.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import text

from cloudoptics.audit import log as audit
from cloudoptics.audit.log import Actor
from cloudoptics.connectors.crypto import Encryptor, get_encryptor, waited
from cloudoptics.integrations.jira import client
from cloudoptics.platform.db import get_sessionmaker, scope

log = logging.getLogger(__name__)

SECRET_VERSION = "jira-1"  # noqa: S105 - a format name
#: An access token this close to its expiry is renewed first (its lifetime is ``expires_in``).
RENEW_MARGIN = timedelta(minutes=2)
#: One staff signal per place this often at most, per process (a wrong secret fails every call).
CONFIG_SIGNAL_EVERY_S = 15 * 60
_config_signalled: dict[str, float] = {}
TokenKind = Literal["access", "refresh"]

# Literal statements only; values are always bound parameters.
READ_CONNECTION = text(
    "SELECT id, tenant_id, status, sites, cloud_id, site_name, site_url, scope, access_enc, "
    "refresh_enc, access_expires_at, token_version, project_id, project_key, project_name, "
    "issue_type_id, issue_type_name, connected_by, connected_at, last_used_at, last_error "
    "FROM jira_connection"
)
READ_CONNECTION_BY_ID = text(
    "SELECT id, tenant_id, status, sites, cloud_id, site_name, site_url, scope, access_enc, "
    "refresh_enc, access_expires_at, token_version, project_id, project_key, project_name, "
    "issue_type_id, issue_type_name, connected_by, connected_at, last_used_at, last_error "
    "FROM jira_connection WHERE id = :id"
)
STORE_ROTATION = text(
    "UPDATE jira_connection SET access_enc = :a, refresh_enc = :r, access_expires_at = :exp, "
    "scope = :scope, token_version = token_version + 1, last_error = NULL, updated_at = now(), "
    "last_used_at = now() "
    "WHERE id = :id AND token_version = :v AND status = 'connected' RETURNING token_version"
)
# The admin whose Atlassian account the grant is left the workspace or is no longer an admin:
# the tokens go in the same transaction (identity/invites.py). Values are bound parameters.
END_ADMIN_GRANT = text(
    "UPDATE jira_connection SET status = 'reconnect', access_enc = NULL, refresh_enc = NULL, "
    "access_expires_at = NULL, token_version = token_version + 1, last_error = :reason, "
    "updated_at = now() "
    "WHERE tenant_id = :t AND connected_by = :u AND status = 'connected' RETURNING id, site_url"
)
MARK_RECONNECT = text(
    "UPDATE jira_connection SET status = 'reconnect', access_enc = NULL, refresh_enc = NULL, "
    "access_expires_at = NULL, token_version = token_version + 1, "
    "last_error = 'refresh_refused', updated_at = now() "
    "WHERE id = :id AND token_version = :v AND status = 'connected' RETURNING id"
)


class TokenSealError(Exception):
    """A stored ciphertext did not open as this connection's token of that kind."""


class ReconnectNeededError(Exception):
    """Atlassian refused to renew the tokens, or none are stored: sign in to Jira again."""


@dataclass(frozen=True, repr=False)
class Connection:
    """One read of a workspace's ``jira_connection`` row. Tokens only as ciphertext."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    status: str
    sites: list[dict[str, str]]
    cloud_id: str | None
    site_name: str | None
    site_url: str | None
    scope: str
    access_enc: bytes | None
    refresh_enc: bytes | None
    access_expires_at: datetime | None
    token_version: int
    project_id: str | None
    project_key: str | None
    project_name: str | None
    issue_type_id: str | None
    issue_type_name: str | None
    connected_by: uuid.UUID | None
    connected_at: datetime
    last_used_at: datetime
    last_error: str | None

    def __repr__(self) -> str:
        return f"<jira.Connection {self.id} {self.status} v{self.token_version}>"

    @classmethod
    def of(cls, row: Any) -> Connection:
        sites = row.sites if isinstance(row.sites, list) else []
        return cls(
            id=row.id,
            tenant_id=row.tenant_id,
            status=row.status,
            sites=[s for s in sites if isinstance(s, dict)],
            cloud_id=row.cloud_id,
            site_name=row.site_name,
            site_url=row.site_url,
            scope=row.scope,
            access_enc=bytes(row.access_enc) if row.access_enc is not None else None,
            refresh_enc=bytes(row.refresh_enc) if row.refresh_enc is not None else None,
            access_expires_at=row.access_expires_at,
            token_version=row.token_version,
            project_id=row.project_id,
            project_key=row.project_key,
            project_name=row.project_name,
            issue_type_id=row.issue_type_id,
            issue_type_name=row.issue_type_name,
            connected_by=row.connected_by,
            connected_at=row.connected_at,
            last_used_at=row.last_used_at,
            last_error=row.last_error,
        )

    @property
    def ready(self) -> bool:
        """Connected, with a site, project and issue type chosen: issues can be created."""
        return (
            self.status == "connected"
            and self.cloud_id is not None
            and self.project_id is not None
            and self.issue_type_id is not None
        )


async def read(session: Any) -> Connection | None:
    """The workspace's connection (RLS: the session's workspace only)."""
    row = (await session.execute(READ_CONNECTION)).one_or_none()
    return Connection.of(row) if row is not None else None


# --- sealing -------------------------------------------------------------------------------


def seal(
    encryptor: Encryptor,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    kind: TokenKind,
    token: str,
) -> bytes:
    """Synchronous (KMS is a network call): run it in a thread."""
    body = {"v": SECRET_VERSION, "c": str(connection_id), "k": kind, "t": token}
    return encryptor.encrypt(json.dumps(body), tenant_id)


def unseal(
    encryptor: Encryptor,
    tenant_id: uuid.UUID,
    connection_id: uuid.UUID,
    kind: TokenKind,
    ciphertext: bytes,
) -> str:
    """The token in ``ciphertext`` if it is this connection's ``kind``; else TokenSealError.
    Synchronous: run it in a thread."""
    try:
        body = json.loads(encryptor.decrypt(ciphertext, tenant_id))
    except Exception:  # a wrong workspace, a damaged ciphertext: never say more
        raise TokenSealError from None
    if (
        not isinstance(body, dict)
        or body.get("v") != SECRET_VERSION
        or body.get("c") != str(connection_id)
        or body.get("k") != kind
        or not isinstance(body.get("t"), str)
    ):
        raise TokenSealError
    return str(body["t"])


def encryptor_for(*, request: bool) -> Encryptor:
    """The encryptor; in a request with the bounded KMS client (``crypto.waited``)."""
    return waited(get_encryptor()) if request else get_encryptor()


async def seal_grant(
    encryptor: Encryptor, tenant_id: uuid.UUID, connection_id: uuid.UUID, grant: client.Grant
) -> tuple[bytes, bytes]:
    return await asyncio.to_thread(
        lambda: (
            seal(encryptor, tenant_id, connection_id, "access", grant.access),
            seal(encryptor, tenant_id, connection_id, "refresh", grant.refresh),
        )
    )


# --- renewal --------------------------------------------------------------------------------

# Atlassian refused a renewal with 403 and a code other than invalid_grant: maybe a grant ended
# in a way Atlassian's docs do not describe. The tokens stay (RFC 6749 §5.2: only invalid_grant
# says the grant is gone); Settings asks an admin to sign in again, and a renewal or sign-in that
# works clears it (STORE_ROTATION, SAVE_CONNECTION). A 401 or 400 is our own client
# (invalid_client): staff are told, no admin is asked.
MARK_REFUSED = text(
    "UPDATE jira_connection SET last_error = 'access_refused', updated_at = now() "
    "WHERE id = :id AND token_version = :v AND status = 'connected' RETURNING id"
)


def due(expires_at: datetime | None, now: datetime | None = None) -> bool:
    if expires_at is None:
        return True
    return expires_at <= (now or datetime.now(UTC)) + RENEW_MARGIN


async def _store_rotation(conn: Connection, access: bytes, refresh: bytes, grant: Any) -> bool:
    """Store renewed tokens over the version renewed; False when another change came first."""
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=conn.tenant_id)
        row = (
            await s.execute(
                STORE_ROTATION,
                {
                    "a": access,
                    "r": refresh,
                    "exp": grant.expires_at,
                    "scope": grant.scope,
                    "id": conn.id,
                    "v": conn.token_version,
                },
            )
        ).one_or_none()
    return row is not None


async def _mark_reconnect(conn: Connection) -> Connection | None:
    """Atlassian refused the renewal: drop the tokens and ask for a new sign-in, unless another
    renewal stored newer tokens meanwhile (returned, to be used instead)."""
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=conn.tenant_id)
        marked = (
            await s.execute(MARK_RECONNECT, {"id": conn.id, "v": conn.token_version})
        ).one_or_none()
        if marked is None:
            row = (await s.execute(READ_CONNECTION_BY_ID, {"id": conn.id})).one_or_none()
            newer = Connection.of(row) if row is not None else None
            if newer is not None and newer.status == "connected":
                return newer
            return None
        # The audit row last: it takes the chain's lock (lock order, ADR-029 §8).
        await audit.record(
            s,
            tenant_id=conn.tenant_id,
            actor=Actor(type="system"),
            action="jira.reconnect_needed",
            target_type="jira_connection",
            target_id=str(conn.id),
            before={"status": "connected"},
            after={"status": "reconnect", "reason": "refresh_refused"},
        )
    return None


async def _mark_refused(conn: Connection) -> None:
    """Keep the tokens; mark the connection for Settings. Not over a newer pair (another
    renewal or a new sign-in came first)."""
    try:
        async with get_sessionmaker()() as s, s.begin():
            await scope(s, tenant_id=conn.tenant_id)
            await s.execute(MARK_REFUSED, {"id": conn.id, "v": conn.token_version})
    except Exception as err:  # the mark must not hide the error it reports
        log.warning("jira refused access not marked (%s)", type(err).__name__)


class TokenSource:
    """A valid access token for one connection, renewed when due or when Jira said 401.

    Use it with no database connection held: it may call Atlassian, and it stores a renewal
    in a short transaction of its own (the outcome must stay even if the caller's work fails).
    """

    def __init__(self, conn: Connection, *, request: bool) -> None:
        self.conn = conn
        self.encryptor = encryptor_for(request=request)
        self._access: str | None = None
        self.renewed = False

    async def access(self, *, force: bool = False) -> str:
        conn = self.conn
        if conn.status != "connected" or conn.access_enc is None or conn.refresh_enc is None:
            raise ReconnectNeededError
        if self._access is not None and not force:
            return self._access
        if not force and not due(conn.access_expires_at):
            self._access = await asyncio.to_thread(
                unseal, self.encryptor, conn.tenant_id, conn.id, "access", conn.access_enc
            )
            return self._access
        return await self._renew()

    async def _renew(self) -> str:
        conn = self.conn
        assert conn.refresh_enc is not None
        token = await asyncio.to_thread(
            unseal, self.encryptor, conn.tenant_id, conn.id, "refresh", conn.refresh_enc
        )
        try:
            grant = await client.refresh(token, conn.scope)
        except client.JiraError as exc:
            if exc.kind == "misconfigured":
                if exc.status == 403:
                    await _mark_refused(conn)
                await signal_config_error(exc, "renewal")
                raise  # the grant stays; try again later, or an admin signs in again
            if exc.kind != "grant_gone":
                raise  # no answer, or busy: the stored tokens stay; try again later
            newer = await _mark_reconnect(conn)
            if newer is None or newer.token_version == conn.token_version:
                raise ReconnectNeededError from None
            self.conn = newer
            self._access = None
            return await self.access()
        access, refresh = await seal_grant(self.encryptor, conn.tenant_id, conn.id, grant)
        if await _store_rotation(conn, access, refresh, grant):
            self.conn = _replace_tokens(conn, access, refresh, grant)
        # Lost the race: the stored pair is another renewal's; ours still works for this call.
        self.renewed = True
        self._access = grant.access
        return grant.access


AdminGone = Literal["admin_removed", "admin_demoted"]


async def end_admin_grant(
    session: Any, tenant_id: uuid.UUID, user_id: uuid.UUID, reason: AdminGone
) -> Any:
    """Delete the tokens of the grant ``user_id`` made, if they made the workspace's one, and
    ask for a new sign-in. In the caller's transaction (the member change); call
    ``record_admin_grant_ended`` with the result after the caller's own audit row."""
    return (
        await session.execute(END_ADMIN_GRANT, {"t": tenant_id, "u": user_id, "reason": reason})
    ).one_or_none()


async def record_admin_grant_ended(
    session: Any, tenant_id: uuid.UUID, actor: Actor, ended: Any, reason: AdminGone
) -> None:
    if ended is None:
        return
    await audit.record(
        session,
        tenant_id=tenant_id,
        actor=actor,
        action="jira.reconnect_needed",
        target_type="jira_connection",
        target_id=str(ended.id),
        before={"status": "connected", "site": ended.site_url},
        after={"status": "reconnect", "reason": reason},
    )


def forget_config_signals() -> None:
    """Tests: the next config error signals again."""
    _config_signalled.clear()


async def signal_config_error(exc: client.JiraError, where: Literal["renewal", "sign_in"]) -> None:
    """Atlassian refused Cloudoptics' own app (not a customer's grant): tell staff.

    A fixed log line with the kind and status, and a row on the platform audit chain (tenant
    NULL, read by the staff console only). Never a token, the secret or Atlassian's body; the
    error code is Atlassian's ``error`` value, kept only when it is a plain RFC 6749 code."""
    log.error(
        "jira oauth client refused by Atlassian (check the client id and secret): %s %s %s",
        where,
        exc.kind,
        exc.status,
    )
    now = time.monotonic()
    last = _config_signalled.get(where)
    if last is not None and now - last < CONFIG_SIGNAL_EVERY_S:
        return
    _config_signalled[where] = now
    try:
        async with get_sessionmaker()() as s, s.begin():
            await audit.record(
                s,
                tenant_id=None,
                actor=Actor(type="system"),
                action="jira.client_refused",
                target_type="jira_app",
                target_id="atlassian",
                after={"where": where, "kind": exc.kind, "status": exc.status, "code": exc.code},
            )
    except Exception as err:  # the signal must not hide the error it reports
        log.warning("jira config signal not stored (%s)", type(err).__name__)


def _replace_tokens(conn: Connection, access: bytes, refresh: bytes, grant: Any) -> Connection:
    values = dict(conn.__dict__)
    values.update(
        access_enc=access,
        refresh_enc=refresh,
        access_expires_at=grant.expires_at,
        scope=grant.scope,
        token_version=conn.token_version + 1,
        last_used_at=datetime.now(UTC),
    )
    return Connection(**values)
