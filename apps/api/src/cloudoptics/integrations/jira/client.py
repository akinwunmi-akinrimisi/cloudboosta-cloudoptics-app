"""Atlassian's documented requests for Jira Cloud (ADR-033 §2-§4; read 25 Dec 2026).

OAuth 2.0 (3LO), "OAuth 2.0 (3LO) apps":

- the browser goes to ``https://auth.atlassian.com/authorize`` with ``audience=api.atlassian.com``,
  ``client_id``, ``scope`` (space-separated), ``redirect_uri`` ("the callback URL configured in
  Authorization for your app"), ``state`` ("a value that is associated with the user ... that
  cannot be guessed"), ``response_type=code`` and ``prompt=consent``. No PKCE parameter is
  documented, so none is sent;
- ``POST https://auth.atlassian.com/oauth/token`` (JSON body) trades the code for an access
  token, and, because the scope has ``offline_access``, a refresh token;
- the same endpoint with ``grant_type=refresh_token`` renews them: "rotating refresh tokens ...
  the refresh token you used for the request is disabled"; a 10-minute reuse interval; "403
  Forbidden with {"error": "invalid_grant", ...}" when the user must sign in again;
- ``GET https://api.atlassian.com/oauth/token/accessible-resources`` lists the sites (``id`` is
  the cloudid); API calls go to ``https://api.atlassian.com/ex/jira/{cloudid}/{api}``, never to
  the site's own address. No revocation endpoint is documented.

Jira REST v3 (OpenAPI ``swagger-v3.v3.json``): ``GET /rest/api/3/project/search``
(``read:jira-work``), ``GET /rest/api/3/issue/createmeta/{projectIdOrKey}/issuetypes``
(``read:jira-work``), ``POST /rest/api/3/issue`` (``write:jira-work``; 201 ``CreatedIssue``;
400/401/403/422 ``ErrorCollection``). Rate limiting ("Rate limiting", Jira Cloud): 429 with
``Retry-After`` in integer seconds; "Only retry if the API is idempotent and the response
includes a Retry-After header".

Failures are classed by what a caller may do next (``JiraError.kind``):

- ``refused``: a definite no from the API (4xx other than 401 and 429); trying again will not
  help;
- ``grant_gone``: the token endpoint answered ``invalid_grant``: "The provided authorization
  grant (e.g., authorization code, resource owner credentials) or refresh token is invalid,
  expired, revoked, does not match the redirection URI used in the authorization request, or
  was issued to another client" (RFC 6749 section 5.2). Atlassian answers it with 403 for a
  refresh token that is unknown, expired or no longer valid (OAuth 2.0 (3LO) apps). Only this
  says the customer's grant is no good;
- ``misconfigured``: any other refusal from the token endpoint (``invalid_client``,
  ``unauthorized_client``, ``invalid_request``, a body without a code): about our own client
  (its id, secret or request), not the customer's grant. The grant is kept and staff are told;
- ``unauthorized``: 401 from the API: renew the access token once, then try again;
- ``rate_limited``: 429; wait ``retry_after`` seconds (the request was not carried out);
- ``unavailable``: no answer, a 5xx to a read, or a connection that never opened: nothing was
  done, so trying again later is safe;
- ``unconfirmed``: a write that may have been received (a timeout or a broken connection after
  sending, a 5xx, or a 201 we cannot read). Never sent again automatically: Jira has no
  idempotency key for Create issue, so a second send could make a second issue;
- ``bad_answer``: a 2xx whose body does not have the documented shape.

No token, code, secret or response body is ever put in an exception, a log line or a repr.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

import httpx

from cloudoptics.platform.settings import get_settings

AUTH_URL = "https://auth.atlassian.com"
API_URL = "https://api.atlassian.com"
AUDIENCE = "api.atlassian.com"
#: Least privilege (ADR-033 §3): reading projects and issue types (``read:jira-work``), creating
#: the issue (``write:jira-work``) and renewing without the person (``offline_access``). No
#: ``read:jira-user``: nothing reads people.
SCOPES = ("read:jira-work", "write:jira-work", "offline_access")
REQUIRED_SCOPES = frozenset(("read:jira-work", "write:jira-work"))

#: httpx timeouts are per step; ``DEADLINE_S`` bounds a whole call (a person may be waiting).
TIMEOUT = httpx.Timeout(8.0, connect=3.0)
DEADLINE_S = 10.0
#: The token formats are not documented (access tokens are long JWTs); a sanity bound only.
TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~+/=-]{16,8192}")
CLOUD_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
NUMERIC_ID = re.compile(r"[0-9]{1,20}")
#: "Project keys must start with an uppercase letter, followed by one or more uppercase
#: alphanumeric characters" (ErrorCollection example); underscores are allowed by older keys.
PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,99}")
ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,99}-[0-9]{1,12}")
MAX_PROJECTS = 200
MAX_SITES = 50
DEFAULT_LIFETIME = timedelta(hours=1)
MAX_LIFETIME = timedelta(days=1)
DEFAULT_RETRY_AFTER = 60
MAX_RETRY_AFTER = 3600

Kind = Literal[
    "refused",
    "unauthorized",
    "rate_limited",
    "unavailable",
    "unconfirmed",
    "bad_answer",
    "grant_gone",
    "misconfigured",
]

_transport: httpx.AsyncBaseTransport | None = None


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Tests and the E2E server answer Atlassian's requests with a fake."""
    global _transport
    _transport = transport


class JiraError(Exception):
    """Atlassian refused or did not answer. Holds a status and a short code, never a token."""

    def __init__(
        self, kind: Kind, code: str, status: int | None = None, retry_after: int | None = None
    ) -> None:
        super().__init__(f"{kind}: {code}")
        self.kind: Kind = kind
        self.code = code
        self.status = status
        self.retry_after = retry_after


@dataclass(frozen=True, repr=False)
class Grant:
    access: str
    refresh: str
    expires_at: datetime
    scope: str

    def __repr__(self) -> str:
        return f"<jira.Grant expires={self.expires_at:%Y-%m-%dT%H:%M}Z scope={self.scope!r}>"


@dataclass(frozen=True)
class Site:
    id: str
    name: str
    url: str


@dataclass(frozen=True)
class Project:
    id: str
    key: str
    name: str


@dataclass(frozen=True)
class IssueType:
    id: str
    name: str


@dataclass(frozen=True)
class Created:
    id: str
    key: str


# --- shapes ----------------------------------------------------------------------------------


def site_url(value: object) -> str | None:
    """An https address with a host only (no user info, port, path, query or fragment)."""
    if not isinstance(value, str):
        return None
    parts = urlsplit(value.strip())
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host)
        or parts.netloc.lower() != host
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        return None
    return f"https://{host}"


def _name(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text[:limit] if text else None


def retry_after(response: httpx.Response) -> int:
    """``Retry-After`` in integer seconds (Atlassian's form), within 1 s and 1 hour."""
    try:
        seconds = int(response.headers.get("retry-after", ""))
    except ValueError:
        return DEFAULT_RETRY_AFTER
    return max(1, min(seconds, MAX_RETRY_AFTER))


def _oauth_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code):
        return code
    return "client_error"


# --- sending -----------------------------------------------------------------------------------


async def _send(
    method: str,
    url: str,
    *,
    bearer: str | None = None,
    json: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    write: bool = False,
    oauth: bool = False,
) -> httpx.Response:
    """One request. Raises ``JiraError`` for every answer but a 2xx (see the module)."""
    headers = {"Accept": "application/json", "User-Agent": "cloudoptics"}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    try:
        async with asyncio.timeout(DEADLINE_S):
            async with httpx.AsyncClient(
                transport=_transport, timeout=TIMEOUT, follow_redirects=False
            ) as http:
                response = await http.request(
                    method, url, headers=headers, json=json, params=params
                )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        # The connection never opened: nothing reached Atlassian.
        raise JiraError("unavailable", f"network_{type(exc).__name__}") from None
    except (httpx.HTTPError, TimeoutError) as exc:
        kind: Kind = "unconfirmed" if write else "unavailable"
        raise JiraError(kind, f"network_{type(exc).__name__}") from None
    status = response.status_code
    if status < 300:
        return response
    if status == 429:
        raise JiraError("rate_limited", "http_429", status, retry_after(response))
    if status >= 500:
        raise JiraError("unconfirmed" if write else "unavailable", f"http_{status}", status)
    if oauth:
        # RFC 6749 section 5.2: only invalid_grant is about the grant; the rest is our client.
        code = _oauth_code(response)
        raise JiraError("grant_gone" if code == "invalid_grant" else "misconfigured", code, status)
    if status == 401:
        raise JiraError("unauthorized", "http_401", status)
    raise JiraError("refused", f"http_{status}", status)


def _body(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        raise JiraError("bad_answer", "invalid_json", response.status_code) from None


# --- OAuth 2.0 (3LO) -------------------------------------------------------------------------


def authorize_url(state: str) -> str:
    settings = get_settings()
    params = {
        "audience": AUDIENCE,
        "client_id": settings.jira_client_id,
        "scope": " ".join(SCOPES),
        "redirect_uri": settings.jira_callback_url,
        "state": state,
        "response_type": "code",
        "prompt": "consent",
    }
    return f"{AUTH_URL}/authorize?{urlencode(params)}"


def _client_auth() -> dict[str, str]:
    settings = get_settings()
    return {
        "client_id": settings.jira_client_id,
        "client_secret": settings.jira_client_secret.get_secret_value(),
    }


def _grant(body: Any, now: datetime, *, previous_scope: str = "") -> Grant:
    if not isinstance(body, dict):
        raise JiraError("bad_answer", "not_an_object")
    access, refresh = body.get("access_token"), body.get("refresh_token")
    if not (isinstance(access, str) and TOKEN_SHAPE.fullmatch(access)):
        raise JiraError("bad_answer", "no_access_token")
    if not (isinstance(refresh, str) and TOKEN_SHAPE.fullmatch(refresh)):
        raise JiraError("bad_answer", "no_refresh_token")
    expires_in = body.get("expires_in")
    lifetime = (
        timedelta(seconds=expires_in)
        if isinstance(expires_in, int) and not isinstance(expires_in, bool)
        else timedelta(0)
    )
    if lifetime <= timedelta(0) or lifetime > MAX_LIFETIME:
        lifetime = DEFAULT_LIFETIME
    scope = body.get("scope")
    return Grant(
        access, refresh, now + lifetime, scope if isinstance(scope, str) else previous_scope
    )


async def exchange(code: str) -> Grant:
    """Trade the callback's code for tokens (``grant_type=authorization_code``)."""
    body = {
        "grant_type": "authorization_code",
        **_client_auth(),
        "code": code,
        "redirect_uri": get_settings().jira_callback_url,
    }
    response = await _send("POST", f"{AUTH_URL}/oauth/token", json=body, oauth=True)
    return _grant(_body(response), datetime.now(UTC))


async def refresh(token: str, scope: str = "") -> Grant:
    """New access and refresh tokens; the refresh token sent is disabled (rotation)."""
    body = {"grant_type": "refresh_token", **_client_auth(), "refresh_token": token}
    response = await _send("POST", f"{AUTH_URL}/oauth/token", json=body, oauth=True)
    return _grant(_body(response), datetime.now(UTC), previous_scope=scope)


def missing_scopes(scope: str) -> set[str]:
    return set(REQUIRED_SCOPES - set(scope.split()))


async def sites(access: str) -> list[Site]:
    """The Jira sites this grant can create issues in: ``accessible-resources`` entries whose
    scopes have ``write:jira-work`` ("infer the type of container from its scopes"), with a
    valid cloudid and a plain https address; first entry wins for a repeated id."""
    response = await _send("GET", f"{API_URL}/oauth/token/accessible-resources", bearer=access)
    body = _body(response)
    if not isinstance(body, list):
        raise JiraError("bad_answer", "not_a_list")
    found: dict[str, Site] = {}
    for item in body:
        if not isinstance(item, dict) or len(found) >= MAX_SITES:
            continue
        scopes = item.get("scopes")
        cloud, name, url = item.get("id"), _name(item.get("name")), site_url(item.get("url"))
        if (
            isinstance(scopes, list)
            and "write:jira-work" in scopes
            and isinstance(cloud, str)
            and CLOUD_ID.fullmatch(cloud)
            and name
            and url
            and cloud not in found
        ):
            found[cloud] = Site(cloud, name, url)
    return list(found.values())


# --- Jira REST v3 ----------------------------------------------------------------------------


def _api(cloud_id: str, path: str) -> str:
    if not CLOUD_ID.fullmatch(cloud_id):
        raise ValueError("not a cloudid")
    return f"{API_URL}/ex/jira/{cloud_id}/rest/api/3/{path}"


def _numeric(value: str) -> str:
    if not NUMERIC_ID.fullmatch(value):
        raise ValueError("not a numeric id")
    return value


async def projects(
    access: str, cloud_id: str, *, project_id: str | None = None, page_size: int = 50
) -> list[Project]:
    """Projects the user can create issues in (``action=create``), by name, at most
    ``MAX_PROJECTS``; ``project_id`` asks for that one only."""
    url = _api(cloud_id, "project/search")
    found: list[Project] = []
    start = 0
    while len(found) < MAX_PROJECTS:
        params = {
            "action": "create",
            "orderBy": "name",
            "startAt": str(start),
            "maxResults": str(page_size),
        }
        if project_id is not None:
            params["id"] = _numeric(project_id)
        body = _body(await _send("GET", url, bearer=access, params=params))
        values = body.get("values") if isinstance(body, dict) else None
        if not isinstance(values, list):
            raise JiraError("bad_answer", "no_values")
        for v in values:
            if not isinstance(v, dict):
                continue
            pid, key, name = v.get("id"), v.get("key"), _name(v.get("name"))
            if (
                isinstance(pid, str)
                and NUMERIC_ID.fullmatch(pid)
                and isinstance(key, str)
                and PROJECT_KEY.fullmatch(key)
                and name
            ):
                found.append(Project(pid, key, name))
        if body.get("isLast") is not False or not values:
            break
        start += len(values)
    return found[:MAX_PROJECTS]


async def issue_types(access: str, cloud_id: str, project_id: str) -> list[IssueType]:
    """The project's issue types the user can create, subtasks left out (a subtask needs a
    parent issue)."""
    url = _api(cloud_id, f"issue/createmeta/{_numeric(project_id)}/issuetypes")
    body = _body(await _send("GET", url, bearer=access, params={"maxResults": "200"}))
    items = body.get("issueTypes") if isinstance(body, dict) else None
    if not isinstance(items, list):
        raise JiraError("bad_answer", "no_issue_types")
    out = []
    for t in items:
        if not isinstance(t, dict) or t.get("subtask") is not False:
            continue
        tid, name = t.get("id"), _name(t.get("name"))
        if isinstance(tid, str) and NUMERIC_ID.fullmatch(tid) and name:
            out.append(IssueType(tid, name))
    return out


async def create_issue(access: str, cloud_id: str, fields: dict[str, Any]) -> Created:
    """``POST /rest/api/3/issue``. A 201 we cannot read is ``unconfirmed``: the issue exists."""
    response = await _send(
        "POST", _api(cloud_id, "issue"), bearer=access, json={"fields": fields}, write=True
    )
    try:
        body = response.json()
    except ValueError:
        body = None
    issue_id = body.get("id") if isinstance(body, dict) else None
    key = body.get("key") if isinstance(body, dict) else None
    if not (
        isinstance(issue_id, str)
        and NUMERIC_ID.fullmatch(issue_id)
        and isinstance(key, str)
        and ISSUE_KEY.fullmatch(key)
    ):
        raise JiraError("unconfirmed", "unreadable_created", response.status_code)
    return Created(issue_id, key)
