"""Jira Cloud: connect a site, choose where issues go, create one from a recommendation
(PRD v2 §4b, 4b-JIRA; ADR-033).

Behind ``CLOUDOPTICS_JIRA_ISSUES`` (off by default): with it off every route here answers 404
before anything else runs, and nothing calls Atlassian.

- ``GET .../integrations/jira`` (viewer): connected or not, the site, project and issue type;
- ``POST .../integrations/jira/oauth/start`` (admin): a one-time sign-in link (10 minutes);
- ``POST .../integrations/jira/oauth/callback`` (admin): the state is used up (single use, this
  admin, this workspace), then the code is traded for tokens and the sites read, with no
  database connection held; the tokens are stored encrypted;
- ``GET .../integrations/jira/projects?site=`` and ``.../projects/{id}/issue-types?site=``
  (admin): what the signed-in Jira user can create issues in;
- ``PUT .../integrations/jira/target`` (admin): the site, project and issue type, checked
  against Jira first;
- ``DELETE .../integrations/jira`` (admin): the tokens are deleted. Atlassian documents no way
  for an app to revoke a grant, so the web app tells the admin where to remove the app;
- ``GET`` / ``POST .../recommendations/{id}/jira-issue`` (viewer / member): the issue for this
  recommendation; asking again returns the same one (one per recommendation and site).

No token is ever returned, logged or audited.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from cloudoptics.audit import log as audit
from cloudoptics.identity.deps import (
    AdminAccess,
    MemberAccess,
    Session,
    TenantAccess,
    ViewerAccess,
)
from cloudoptics.integrations.jira import client, jobs, tokens
from cloudoptics.platform import db
from cloudoptics.platform.api import ApiModel, ApiProblem, user_actor
from cloudoptics.platform.ids import uuid7
from cloudoptics.platform.settings import get_settings

log = logging.getLogger(__name__)

STATE_MINUTES = 10
CLOUD_ID_PATTERN = r"^[A-Za-z0-9-]{1,64}$"
NUMERIC_PATTERN = r"^[0-9]{1,20}$"


def enabled() -> None:
    """404 while the feature is off: after the workspace and role checks every route has (so
    it answers as any route to a stranger or a support session), before anything of Jira."""
    if not get_settings().jira_issues:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


async def _viewer(access: ViewerAccess) -> TenantAccess:
    enabled()
    return access


async def _member(access: MemberAccess) -> TenantAccess:
    enabled()
    return access


async def _admin(access: AdminAccess) -> TenantAccess:
    enabled()
    return access


JiraViewer = Annotated[TenantAccess, Depends(_viewer)]
JiraMember = Annotated[TenantAccess, Depends(_member)]
JiraAdmin = Annotated[TenantAccess, Depends(_admin)]

router = APIRouter(prefix="/v1/tenants/{tenant_id}/integrations/jira", tags=["integrations"])
issue_router = APIRouter(
    prefix="/v1/tenants/{tenant_id}/recommendations/{recommendation_id}/jira-issue",
    tags=["integrations"],
)

# Literal statements only; request values are always bound parameters.
PURGE_STATES = text("DELETE FROM oauth_state WHERE expires_at < now() - interval '1 day'")
INSERT_STATE = text(
    "INSERT INTO oauth_state (id, tenant_id, user_id, provider, state_hash, expires_at) "
    "VALUES (:id, :t, :u, 'jira', :h, now() + make_interval(mins => :minutes))"
)
# Single use: the update wins once. Another workspace's row is invisible (RLS); another
# user's, a used one and an expired one do not match.
CONSUME_STATE = text(
    "UPDATE oauth_state SET used_at = now() WHERE state_hash = :h AND user_id = :u "
    "AND provider = 'jira' AND used_at IS NULL AND expires_at > now() RETURNING id"
)
# ``id`` is kept on a new sign-in, so the stored ciphertexts (bound to it) stay valid; a row
# another admin made meanwhile (another id) is not overwritten.
SAVE_CONNECTION = text(
    "INSERT INTO jira_connection (id, tenant_id, status, sites, cloud_id, site_name, site_url, "
    "scope, access_enc, refresh_enc, access_expires_at, project_id, project_key, project_name, "
    "issue_type_id, issue_type_name, connected_by) "
    "VALUES (:id, :t, 'connected', CAST(:sites AS jsonb), :cloud_id, :site_name, :site_url, "
    ":scope, :access, :refresh, :expires, :project_id, :project_key, :project_name, "
    ":issue_type_id, :issue_type_name, :by) "
    "ON CONFLICT (tenant_id) DO UPDATE SET status = 'connected', sites = EXCLUDED.sites, "
    "cloud_id = EXCLUDED.cloud_id, site_name = EXCLUDED.site_name, "
    "site_url = EXCLUDED.site_url, scope = EXCLUDED.scope, access_enc = EXCLUDED.access_enc, "
    "refresh_enc = EXCLUDED.refresh_enc, access_expires_at = EXCLUDED.access_expires_at, "
    "token_version = jira_connection.token_version + 1, project_id = EXCLUDED.project_id, "
    "project_key = EXCLUDED.project_key, project_name = EXCLUDED.project_name, "
    "issue_type_id = EXCLUDED.issue_type_id, issue_type_name = EXCLUDED.issue_type_name, "
    "connected_by = EXCLUDED.connected_by, connected_at = now(), last_used_at = now(), "
    "updated_at = now(), last_error = NULL WHERE jira_connection.id = EXCLUDED.id RETURNING id"
)
# The caller's role again, after Atlassian answered, in the transaction that stores the grant.
# A member change locks the workspace's memberships FOR UPDATE first (identity/invites.py), so
# the two take turns: either this sees the change, or the change waits and then ends the grant
# it finds (ADR-033 §4).
ROLE_NOW = text("SELECT role FROM membership WHERE tenant_id = :t AND user_id = :u FOR SHARE")
SET_TARGET = text(
    "UPDATE jira_connection SET cloud_id = :cloud_id, site_name = :site_name, "
    "site_url = :site_url, project_id = :project_id, project_key = :project_key, "
    "project_name = :project_name, issue_type_id = :issue_type_id, "
    "issue_type_name = :issue_type_name, updated_at = now() "
    "WHERE id = :id AND status = 'connected' RETURNING id"
)
# ``tenant_id`` as well as RLS (defence in depth).
DELETE_CONNECTION = text(
    "DELETE FROM jira_connection WHERE tenant_id = :t RETURNING id, cloud_id, site_url"
)
# Who connected Jira, for Settings ("Connected by ..."): a current member only.
CONNECTED_BY = text(
    "SELECT coalesce(nullif(u.display_name, ''), u.email::text) AS name FROM membership m "
    "JOIN app_user u ON u.id = m.user_id WHERE m.tenant_id = :t AND m.user_id = :u"
)
LIST_LINKS = text(
    "SELECT id, recommendation_id, cloud_id, site_url, status, issue_key, issue_url, "
    "error_code, attempts, requested_at, created_at FROM jira_issue_link "
    "WHERE recommendation_id = :r ORDER BY requested_at, id"
)
# ``wait_s``: seconds before asking again is allowed (Retry-After after a 429 to Create issue).
GET_LINK = text(
    "SELECT id, recommendation_id, cloud_id, site_url, status, issue_key, issue_url, "
    "error_code, attempts, requested_at, created_at, "
    "GREATEST(0, ceil(EXTRACT(EPOCH FROM not_before - now())))::int AS wait_s "
    "FROM jira_issue_link WHERE recommendation_id = :r AND cloud_id = :cloud_id"
)
# One link per recommendation and site (UNIQUE): asking twice, or two people at once, makes
# one row. The recommendation is read through RLS, so another workspace's id inserts nothing.
REQUEST_LINK = text(
    "INSERT INTO jira_issue_link (id, tenant_id, recommendation_id, cloud_id, site_url, "
    "project_id, issue_type_id, status, requested_by) "
    "SELECT :id, tenant_id, id, :cloud_id, :site_url, :project_id, :issue_type_id, 'queued', :u "
    "FROM recommendation WHERE id = :r "
    "ON CONFLICT (tenant_id, recommendation_id, cloud_id) DO NOTHING RETURNING id"
)
# A failed link is asked for again: the same row, queued again. ``unconfirmed`` only when the
# person says they checked Jira (the first try may have made the issue); never before
# ``not_before`` (Jira's Retry-After).
REQUEUE_LINK = text(
    "UPDATE jira_issue_link SET status = 'queued', error_code = NULL, attempts = 0, "
    "not_before = now(), project_id = :project_id, issue_type_id = :issue_type_id, "
    "requested_by = :u, requested_at = now(), sending_at = NULL "
    "WHERE id = :id AND status = 'failed' AND not_before <= now() "
    "AND (error_code <> 'unconfirmed' OR :checked) RETURNING id"
)


# --- shapes -----------------------------------------------------------------------------------


class JiraSite(ApiModel):
    id: str
    name: str
    url: str


class JiraProject(ApiModel):
    id: str
    key: str
    name: str


class JiraIssueType(ApiModel):
    id: str
    name: str


class JiraStatus(ApiModel):
    #: False until the Atlassian app's client ID and secret are set here.
    configured: bool
    status: Literal["not_connected", "connected", "reconnect"]
    site: JiraSite | None = None
    #: The sites the sign-in can create issues in (several: the admin picks one).
    sites: list[JiraSite] = Field(default_factory=list)
    project: JiraProject | None = None
    issue_type: JiraIssueType | None = None
    #: Issues can be created: connected, with a site, project and issue type chosen.
    ready: bool = False
    connected_at: datetime | None = None
    #: The admin whose Atlassian sign-in is used (their name), while they are a member.
    connected_by: str | None = None
    #: The last sign-in or renewal: Atlassian ends a grant left unused for 90 days.
    last_used_at: datetime | None = None
    #: Atlassian refused the last renewal without saying the grant is gone (invalid_grant):
    #: the tokens are kept, and an admin is asked to connect Jira again.
    access_refused: bool = False


class JiraStart(ApiModel):
    authorize_url: str


class JiraCallback(ApiModel):
    # Atlassian documents no format for the code: a bounded, URL-safe string.
    code: str = Field(min_length=1, max_length=4096, pattern=r"^[A-Za-z0-9._~+/=-]+$")
    state: str = Field(min_length=20, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class JiraTarget(ApiModel):
    site_id: str = Field(pattern=CLOUD_ID_PATTERN)
    project_id: str = Field(pattern=NUMERIC_PATTERN)
    issue_type_id: str = Field(pattern=NUMERIC_PATTERN)


class JiraIssueLink(ApiModel):
    id: uuid.UUID
    recommendation_id: uuid.UUID
    site_url: str
    status: Literal["queued", "sending", "created", "failed"]
    issue_key: str | None
    issue_url: str | None
    error_code: str | None
    requested_at: datetime
    created_at: datetime | None


class JiraIssues(ApiModel):
    items: list[JiraIssueLink]


class JiraIssueRequest(ApiModel):
    #: After an ``unconfirmed`` failure: the person checked the Jira project and found no issue.
    checked_jira: bool = False


# --- helpers ----------------------------------------------------------------------------------


def state_hash(state: str) -> bytes:
    return hashlib.sha256(b"cloudoptics/jira-oauth-state:" + state.encode()).digest()


def _configured() -> None:
    if not get_settings().jira_configured:
        raise ApiProblem(
            status.HTTP_404_NOT_FOUND,
            "jira_not_configured",
            "Jira is not set up on this Cloudoptics yet.",
        )


def _reconnect() -> ApiProblem:
    return ApiProblem(
        status.HTTP_409_CONFLICT,
        "jira_reconnect",
        "Jira needs to be connected again. An admin can do it in Settings.",
    )


def _problem(exc: client.JiraError) -> ApiProblem:
    """Atlassian's answer as one of ours. Never its body: it could echo what we sent."""
    if exc.kind == "misconfigured":
        return ApiProblem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "jira_unavailable",
            "Jira cannot be reached from Cloudoptics right now. Our team has been told; "
            "try again later.",
            headers={"Retry-After": "300"},
        )
    if exc.kind in ("rate_limited", "unavailable", "unconfirmed", "bad_answer"):
        wait = exc.retry_after or 30
        return ApiProblem(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "jira_unavailable",
            f"Jira did not answer in time. Try again in {wait} seconds.",
            headers={"Retry-After": str(wait)},
        )
    return ApiProblem(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "jira_refused",
        "Jira refused the request. Check that your Jira user can create issues there.",
    )


async def _sign_in_problem(exc: client.JiraError) -> ApiProblem:
    log.warning("jira sign-in not completed: %s %s", exc.kind, exc.code)
    if exc.kind == "misconfigured":
        await tokens.signal_config_error(exc, "sign_in")
    if exc.kind in ("refused", "unauthorized", "grant_gone"):
        return ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "oauth_refused",
            "Atlassian did not complete the sign-in. Click Connect Jira again.",
        )
    return _problem(exc)


def _sites(conn: tokens.Connection) -> list[JiraSite]:
    out = []
    for s in conn.sites:
        if all(isinstance(s.get(k), str) for k in ("id", "name", "url")):
            out.append(JiraSite(id=s["id"], name=s["name"], url=s["url"]))
    return out


def view(conn: tokens.Connection | None, connected_by: str | None = None) -> JiraStatus:
    configured = get_settings().jira_configured
    if conn is None:
        return JiraStatus(configured=configured, status="not_connected")
    site = (
        JiraSite(id=conn.cloud_id, name=conn.site_name or "", url=conn.site_url or "")
        if conn.cloud_id
        else None
    )
    project = (
        JiraProject(id=conn.project_id, key=conn.project_key or "", name=conn.project_name or "")
        if conn.project_id
        else None
    )
    issue_type = (
        JiraIssueType(id=conn.issue_type_id, name=conn.issue_type_name or "")
        if conn.issue_type_id
        else None
    )
    return JiraStatus(
        configured=configured,
        status="connected" if conn.status == "connected" else "reconnect",
        site=site,
        sites=_sites(conn),
        project=project,
        issue_type=issue_type,
        ready=conn.ready,
        connected_at=conn.connected_at,
        connected_by=connected_by,
        last_used_at=conn.last_used_at,
        access_refused=conn.status == "connected" and conn.last_error == "access_refused",
    )


async def _status(session: AsyncSession) -> JiraStatus:
    conn = await tokens.read(session)
    name = None
    if conn is not None and conn.connected_by is not None:
        name = (
            await session.execute(CONNECTED_BY, {"t": conn.tenant_id, "u": conn.connected_by})
        ).scalar_one_or_none()
    return view(conn, name)


async def _connected(session: AsyncSession) -> tokens.Connection:
    conn = await tokens.read(session)
    if conn is None:
        raise ApiProblem(status.HTTP_404_NOT_FOUND, "jira_not_connected", "Jira is not connected.")
    if conn.status != "connected":
        raise _reconnect()
    return conn


async def call[T](source: tokens.TokenSource, fn: Callable[[str], Awaitable[T]]) -> T:
    """``fn`` with a valid access token; on a 401, one forced renewal and one more try."""
    try:
        try:
            return await fn(await source.access())
        except client.JiraError as exc:
            if exc.kind != "unauthorized":
                raise
        return await fn(await source.access(force=True))
    except (tokens.ReconnectNeededError, tokens.TokenSealError):
        raise _reconnect() from None
    except client.JiraError as exc:
        log.warning("jira call refused: %s %s", exc.kind, exc.code)
        raise _problem(exc) from None


def _site_of(conn: tokens.Connection, site_id: str) -> JiraSite:
    for site in _sites(conn):
        if site.id == site_id:
            return site
    raise ApiProblem(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "jira_site",
        "That Jira site is not one this sign-in can use.",
    )


# --- connecting -------------------------------------------------------------------------------


@router.get("", response_model=JiraStatus)
async def jira_status(access: JiraViewer, session: Session) -> JiraStatus:
    return await _status(session)


@router.post("/oauth/start", response_model=JiraStart, status_code=status.HTTP_201_CREATED)
async def oauth_start(access: JiraAdmin, session: Session) -> JiraStart:
    """A one-time sign-in link for this admin and workspace (10 minutes)."""
    await _plan(session, access.tenant_id)
    _configured()
    state = secrets.token_urlsafe(32)
    await session.execute(PURGE_STATES)
    await session.execute(
        INSERT_STATE,
        {
            "id": uuid7(),
            "t": access.tenant_id,
            "u": access.binding_id,
            "h": state_hash(state),
            "minutes": STATE_MINUTES,
        },
    )
    return JiraStart(authorize_url=client.authorize_url(state))


def _choose(before: tokens.Connection | None, sites: list[client.Site]) -> dict[str, str | None]:
    """The site after a sign-in: the one chosen before if the grant still has it (with its
    project and issue type), else the only one, else none (the admin picks)."""
    keep = before is not None and any(s.id == before.cloud_id for s in sites)
    chosen = next((s for s in sites if keep and before and s.id == before.cloud_id), None)
    if chosen is None and len(sites) == 1:
        chosen = sites[0]
    out: dict[str, str | None] = {
        "cloud_id": chosen.id if chosen else None,
        "site_name": chosen.name if chosen else None,
        "site_url": chosen.url if chosen else None,
    }
    for key in ("project_id", "project_key", "project_name", "issue_type_id", "issue_type_name"):
        out[key] = getattr(before, key) if keep and before is not None else None
    return out


@router.post("/oauth/callback", response_model=JiraStatus)
async def oauth_callback(
    body: JiraCallback, request: Request, access: JiraAdmin, session: Session
) -> JiraStatus:
    """Atlassian sent the browser back: use the state up, trade the code, read the sites,
    store the tokens encrypted."""
    _configured()
    used = (
        await session.execute(CONSUME_STATE, {"h": state_hash(body.state), "u": access.binding_id})
    ).one_or_none()
    if used is None:
        raise ApiProblem(
            status.HTTP_400_BAD_REQUEST,
            "oauth_state",
            "This sign-in has expired or was already used. Click Connect Jira again.",
        )
    before = await tokens.read(session)
    # Commits: the state stays used even if what follows fails (no replay).
    await db.release(session)
    try:
        grant = await client.exchange(body.code)
    except client.JiraError as exc:
        raise await _sign_in_problem(exc) from None
    # Checked before the grant is used: without both Jira scopes it is not used at all.
    if client.missing_scopes(grant.scope):
        raise ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "jira_scope",
            "The sign-in did not allow Cloudoptics to read and create Jira issues. "
            "Click Connect Jira again and accept.",
        )
    try:
        sites = await client.sites(grant.access)
    except client.JiraError as exc:
        raise await _sign_in_problem(exc) from None
    if not sites:
        raise ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "jira_no_site",
            "This Atlassian account has no Jira site Cloudoptics can create issues in.",
        )
    connection_id = before.id if before is not None else uuid7()
    access_enc, refresh_enc = await tokens.seal_grant(
        tokens.encryptor_for(request=True), access.tenant_id, connection_id, grant
    )
    scope, expires_at = grant.scope, grant.expires_at
    del grant
    await db.resume(session)
    role = (
        await session.execute(ROLE_NOW, {"t": access.tenant_id, "u": access.user.id})
    ).scalar_one_or_none()
    if role != "admin":  # removed or demoted while Atlassian answered: store nothing
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Requires the admin role")
    chosen = _choose(before, sites)
    saved = (
        await session.execute(
            SAVE_CONNECTION,
            {
                "id": connection_id,
                "t": access.tenant_id,
                "sites": json.dumps([{"id": s.id, "name": s.name, "url": s.url} for s in sites]),
                "scope": scope,
                "access": access_enc,
                "refresh": refresh_enc,
                "expires": expires_at,
                "by": access.user.id,
                **chosen,
            },
        )
    ).one_or_none()
    if saved is None:
        raise ApiProblem(
            status.HTTP_409_CONFLICT,
            "jira_changed",
            "Someone else connected Jira at the same time. Reload the page.",
        )
    # The audit row last: it takes the chain's lock (lock order, ADR-029 §8).
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="jira.reconnected" if before is not None else "jira.connected",
        target_type="jira_connection",
        target_id=str(connection_id),
        before={"status": before.status, "site": before.site_url} if before else None,
        after={"status": "connected", "site": chosen["site_url"], "sites": len(sites)},
    )
    return await _status(session)


@router.get("/projects", response_model=list[JiraProject])
async def jira_projects(
    access: JiraAdmin,
    session: Session,
    site: str = Query(pattern=CLOUD_ID_PATTERN),
) -> list[JiraProject]:
    """The projects on ``site`` the signed-in Jira user can create issues in."""
    conn = await _connected(session)
    _site_of(conn, site)
    await db.release(session)
    source = tokens.TokenSource(conn, request=True)
    found = await call(source, lambda token: client.projects(token, site))
    return [JiraProject(id=p.id, key=p.key, name=p.name) for p in found]


@router.get("/projects/{project_id}/issue-types", response_model=list[JiraIssueType])
async def jira_issue_types(
    access: JiraAdmin,
    session: Session,
    project_id: str = Path(pattern=NUMERIC_PATTERN),
    site: str = Query(pattern=CLOUD_ID_PATTERN),
) -> list[JiraIssueType]:
    """The project's issue types the user can create (subtasks left out)."""
    conn = await _connected(session)
    _site_of(conn, site)
    await db.release(session)
    source = tokens.TokenSource(conn, request=True)
    found = await call(source, lambda token: client.issue_types(token, site, project_id))
    return [JiraIssueType(id=t.id, name=t.name) for t in found]


@router.put("/target", response_model=JiraStatus)
async def set_target(
    body: JiraTarget, request: Request, access: JiraAdmin, session: Session
) -> JiraStatus:
    """Where new issues go. The project and issue type are checked with Jira first: the user
    can create issues in that project (``action=create``), of that type."""
    conn = await _connected(session)
    site = _site_of(conn, body.site_id)
    await db.release(session)
    source = tokens.TokenSource(conn, request=True)
    projects = await call(
        source, lambda token: client.projects(token, site.id, project_id=body.project_id)
    )
    project = next((p for p in projects if p.id == body.project_id), None)
    types = (
        await call(source, lambda token: client.issue_types(token, site.id, body.project_id))
        if project is not None
        else []
    )
    issue_type = next((t for t in types if t.id == body.issue_type_id), None)
    if project is None or issue_type is None:
        raise ApiProblem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "jira_target",
            "Your Jira user cannot create that kind of issue in that project.",
        )
    await db.resume(session)
    done = (
        await session.execute(
            SET_TARGET,
            {
                "id": conn.id,
                "cloud_id": site.id,
                "site_name": site.name,
                "site_url": site.url,
                "project_id": project.id,
                "project_key": project.key,
                "project_name": project.name,
                "issue_type_id": issue_type.id,
                "issue_type_name": issue_type.name,
            },
        )
    ).one_or_none()
    if done is None:
        raise _reconnect()
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="jira.target_set",
        target_type="jira_connection",
        target_id=str(conn.id),
        before={
            "site": conn.site_url,
            "project": conn.project_key,
            "issueType": conn.issue_type_name,
        },
        after={"site": site.url, "project": project.key, "issueType": issue_type.name},
    )
    return await _status(session)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(request: Request, access: JiraAdmin, session: Session) -> Response:
    """Delete the stored tokens. Atlassian documents no revocation for 3LO apps: the admin
    removes the app in their Atlassian account (the web app says where)."""
    gone = (await session.execute(DELETE_CONNECTION, {"t": access.tenant_id})).one_or_none()
    if gone is None:
        raise ApiProblem(status.HTTP_404_NOT_FOUND, "jira_not_connected", "Jira is not connected.")
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="jira.disconnected",
        target_type="jira_connection",
        target_id=str(gone.id),
        before={"site": gone.site_url},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- the issue for a recommendation -----------------------------------------------------------


async def plan_allows_jira(session: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Jira issues are on Growth and above (PRD v2 §7).

    TODO(4a-BILL): plans and their limits are not on main yet (4a-BILL is in progress); until
    they are, every workspace may. Replace this with the plan check, answering 402 or 403 with
    the plan's code, when 4a-BILL lands."""
    return True


async def _plan(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """403 ``plan_required`` before anything is written or Atlassian is asked."""
    if not await plan_allows_jira(session, tenant_id):
        raise ApiProblem(
            status.HTTP_403_FORBIDDEN, "plan_required", "Jira issues need the Growth plan."
        )


def _link(row: Any) -> JiraIssueLink:
    return JiraIssueLink.model_validate(row)


@issue_router.get("", response_model=JiraIssues)
async def recommendation_issues(
    recommendation_id: uuid.UUID, access: JiraViewer, session: Session
) -> JiraIssues:
    rows = (await session.execute(LIST_LINKS, {"r": recommendation_id})).all()
    return JiraIssues(items=[_link(r) for r in rows])


@issue_router.post("", response_model=JiraIssueLink)
async def create_issue(
    recommendation_id: uuid.UUID,
    request: Request,
    response: Response,
    access: JiraMember,
    session: Session,
    body: JiraIssueRequest | None = None,
) -> JiraIssueLink:
    """Ask for the recommendation's Jira issue (202: queued now). Asking again returns the same
    link (200); a failed one is queued again."""
    await _plan(session, access.tenant_id)
    conn = await tokens.read(session)
    if conn is not None and conn.status != "connected":
        raise _reconnect()
    if conn is None or not conn.ready:
        raise ApiProblem(
            status.HTTP_409_CONFLICT,
            "jira_not_ready",
            "Jira is not set up for this workspace yet. An admin can connect it in Settings.",
        )
    target = {
        "cloud_id": conn.cloud_id,
        "project_id": conn.project_id,
        "issue_type_id": conn.issue_type_id,
    }
    new = (
        await session.execute(
            REQUEST_LINK,
            {
                "id": uuid7(),
                "r": recommendation_id,
                "site_url": conn.site_url,
                "u": access.user.id,
                **target,
            },
        )
    ).one_or_none()
    row = (
        await session.execute(GET_LINK, {"r": recommendation_id, "cloud_id": conn.cloud_id})
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recommendation not found")
    queued = new is not None
    if not queued and row.status == "failed":
        checked = body is not None and body.checked_jira
        again = (
            await session.execute(
                REQUEUE_LINK,
                {
                    "id": row.id,
                    "u": access.user.id,
                    "checked": checked,
                    "project_id": conn.project_id,
                    "issue_type_id": conn.issue_type_id,
                },
            )
        ).one_or_none()
        if again is None and row.wait_s > 0:
            raise ApiProblem(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "jira_unavailable",
                f"Jira asked Cloudoptics to wait. Try again in {row.wait_s} seconds.",
                headers={"Retry-After": str(row.wait_s)},
            )
        if again is None:
            raise ApiProblem(
                status.HTTP_409_CONFLICT,
                "jira_unconfirmed",
                "Cloudoptics could not confirm whether Jira made this issue. Look for it in "
                "the Jira project first; if it is not there, try again.",
            )
        queued = True
        row = (
            await session.execute(GET_LINK, {"r": recommendation_id, "cloud_id": conn.cloud_id})
        ).one()
    if not queued:
        return _link(row)
    response.status_code = status.HTTP_202_ACCEPTED
    jobs.start_after_commit(session, access.tenant_id, row.id)
    await audit.record(
        session,
        tenant_id=access.tenant_id,
        actor=user_actor(request, access.user.id),
        action="jira.issue_requested",
        target_type="recommendation",
        target_id=str(recommendation_id),
        after={"site": conn.site_url, "project": conn.project_key},
    )
    return _link(row)
