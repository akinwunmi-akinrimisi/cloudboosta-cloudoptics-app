"""A fake Atlassian: the OAuth 2.0 (3LO) authorization server and the Jira Cloud REST v3 API, as
an httpx transport. Every request and answer copies the shapes Atlassian documents (read 25 Dec
2026, ADR-033 Sources); nothing here is guessed from our own code:

- ``GET https://auth.atlassian.com/authorize`` with ``audience=api.atlassian.com``,
  ``client_id``, ``scope`` (space-separated), ``redirect_uri``, ``state``,
  ``response_type=code`` and ``prompt=consent``; the browser comes back to the callback URL with
  ``code`` and ``state`` (``authorize``).
- ``POST https://auth.atlassian.com/oauth/token``, ``Content-Type: application/json``:
  ``{"grant_type": "authorization_code", "client_id", "client_secret", "code", "redirect_uri"}``
  answers ``{"access_token", "expires_in", "scope"}`` plus ``refresh_token`` when the scope had
  ``offline_access``; ``{"grant_type": "refresh_token", "client_id", "client_secret",
  "refresh_token"}`` answers a new access and refresh token ("the refresh token you used for the
  request is disabled"), except that the same refresh token may be exchanged again within the
  10-minute reuse interval; a refused one is ``403 {"error": "invalid_grant",
  "error_description": "Unknown or invalid refresh token."}``.
- ``GET https://api.atlassian.com/oauth/token/accessible-resources``: a list of
  ``{"id", "name", "url", "scopes", "avatarUrl"}``.
- ``GET https://api.atlassian.com/ex/jira/{cloudid}/rest/api/3/project/search``: a
  ``PageBeanProject`` (``isLast``, ``maxResults``, ``nextPage``, ``self``, ``startAt``,
  ``total``, ``values``); ``action=create`` keeps the projects the user can create issues in.
- ``GET .../rest/api/3/issue/createmeta/{projectIdOrKey}/issuetypes``: ``{"issueTypes": [...],
  "maxResults", "startAt", "total"}``, each with ``description``, ``iconUrl``, ``id``, ``name``,
  ``self``, ``subtask``.
- ``POST .../rest/api/3/issue``: ``201 {"id", "key", "self"}``; errors are an
  ``ErrorCollection`` (``{"errorMessages": [...], "errors": {...}}``).
- Rate limiting: ``429`` with ``Retry-After`` (integer seconds), ``X-RateLimit-Reset`` (ISO 8601)
  and ``RateLimit-Reason``.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr

CLIENT_ID = "jira-client-id-test"
CLIENT_SECRET = "jira-client-secret-test-0123456789"  # noqa: S105 - the fake's own
CLOUD_ID = "1324a887-45db-1bf4-1e99-ef0ff456d421"
SITE_URL = "https://your-domain.atlassian.net"
OTHER_CLOUD_ID = "8594f221-9797-5f78-1fa4-485e198d7cd0"
OTHER_SITE_URL = "https://your-domain2.atlassian.net"
REUSE_INTERVAL = timedelta(minutes=10)
LIFETIME_S = 3600

PROJECTS = [
    {"id": "10000", "key": "EX", "name": "Example"},
    {"id": "10001", "key": "ABC", "name": "Alphabetical"},
]
ISSUE_TYPES = [
    {"description": "An error in the code", "id": "1", "name": "Bug", "subtask": False},
    {"description": "A task", "id": "10002", "name": "Task", "subtask": False},
    {"description": "Part of a task", "id": "10003", "name": "Sub-task", "subtask": True},
]

Hook = Callable[[httpx.Request], Awaitable[httpx.Response | None]]


def parse(url: str) -> tuple[str, dict[str, str]]:
    parts = urlsplit(url)
    return parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}


def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers or {})


def error_collection(status: int, *messages: str) -> httpx.Response:
    return _json(status, {"errorMessages": list(messages), "errors": {}})


@dataclass
class Grant:
    scope: str
    sites: list[str]
    account: str


@dataclass
class FakeAtlassian:
    redirect_uri: str
    sites: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "id": CLOUD_ID,
                "name": "Site name",
                "url": SITE_URL,
                "scopes": ["write:jira-work", "read:jira-work"],
                "avatarUrl": "https://site-admin-avatar-cdn.prod.public.atl-paas.net/avatars/240/flag.png",
            }
        ]
    )
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    codes: dict[str, Grant] = field(default_factory=dict)
    access: dict[str, tuple[Grant, datetime]] = field(default_factory=dict)
    # refresh token -> (grant, used_at or None)
    refresh: dict[str, tuple[Grant, datetime | None]] = field(default_factory=dict)
    issues: list[dict[str, Any]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    #: Answer the next requests to a path suffix with these responses (then normally).
    scripted: dict[str, list[httpx.Response]] = field(default_factory=dict)
    #: Called before every request (async): may stop it (a gate) or answer it.
    before: Hook | None = None
    #: Refresh tokens never stop working within the reuse interval (Atlassian's default).
    refused_refresh: set[str] = field(default_factory=set)
    #: Raise this network error on requests to a path suffix (once each).
    network: dict[str, type[Exception]] = field(default_factory=dict)

    # --- the browser's part -----------------------------------------------------------------

    def authorize(self, url: str, *, account: str = "atlassian-account-1") -> dict[str, str]:
        """The user signs in and grants access; returns the callback's query (code, state)."""
        _, q = parse(url)
        assert url.startswith("https://auth.atlassian.com/authorize?"), url
        assert q["audience"] == "api.atlassian.com"
        assert q["client_id"] == CLIENT_ID
        assert q["redirect_uri"] == self.redirect_uri
        assert q["response_type"] == "code" and q["prompt"] == "consent"
        assert q["state"]
        code = secrets.token_urlsafe(24)
        self.codes[code] = Grant(q["scope"], [s["id"] for s in self.sites], account)
        return {"code": code, "state": q["state"]}

    # --- tokens ------------------------------------------------------------------------------

    def _issue(self, grant: Grant, with_refresh: bool) -> dict[str, Any]:
        access = "eyJ" + secrets.token_urlsafe(180)
        self.access[access] = (grant, self.now + timedelta(seconds=LIFETIME_S))
        body: dict[str, Any] = {
            "access_token": access,
            "expires_in": LIFETIME_S,
            "scope": grant.scope,
        }
        if with_refresh:
            refresh = "rt_" + secrets.token_urlsafe(64)
            self.refresh[refresh] = (grant, None)
            body["refresh_token"] = refresh
        return body

    def live_refresh_tokens(self) -> list[str]:
        return [t for t, (_, used) in self.refresh.items() if used is None]

    def all_tokens(self) -> list[str]:
        return [*self.access, *self.refresh]

    def _token(self, body: dict[str, Any]) -> httpx.Response:
        if body.get("client_id") != CLIENT_ID or body.get("client_secret") != CLIENT_SECRET:
            return _json(401, {"error": "access_denied", "error_description": "Unauthorized"})
        kind = body.get("grant_type")
        if kind == "authorization_code":
            grant = self.codes.pop(str(body.get("code")), None)
            if grant is None or body.get("redirect_uri") != self.redirect_uri:
                return _json(
                    403,
                    {"error": "invalid_grant", "error_description": "Invalid authorization code"},
                )
            return _json(200, self._issue(grant, "offline_access" in grant.scope.split()))
        if kind == "refresh_token":
            token = str(body.get("refresh_token"))
            found = self.refresh.get(token)
            if found is None or token in self.refused_refresh:
                return _json(
                    403,
                    {
                        "error": "invalid_grant",
                        "error_description": "Unknown or invalid refresh token.",
                    },
                )
            grant, used = found
            if used is not None and self.now - used > REUSE_INTERVAL:
                return _json(
                    403,
                    {
                        "error": "invalid_grant",
                        "error_description": "Unknown or invalid refresh token.",
                    },
                )
            self.refresh[token] = (grant, used or self.now)
            return _json(200, self._issue(grant, True))
        return _json(400, {"error": "unsupported_grant_type"})

    # --- the API -----------------------------------------------------------------------------

    def _bearer(self, request: httpx.Request) -> Grant | None:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return None
        found = self.access.get(auth.removeprefix("Bearer "))
        if found is None or found[1] <= self.now:
            return None
        return found[0]

    def _api(self, request: httpx.Request, grant: Grant) -> httpx.Response:
        path = request.url.path
        if path == "/oauth/token/accessible-resources":
            return _json(200, [s for s in self.sites if s["id"] in grant.sites])
        prefix = "/ex/jira/"
        if not path.startswith(prefix):
            return error_collection(404, "Not found")
        cloud, _, rest = path[len(prefix) :].partition("/")
        if cloud not in grant.sites:
            return error_collection(404, "Site not found")
        site = next(s for s in self.sites if s["id"] == cloud)
        if request.method == "GET" and rest == "rest/api/3/project/search":
            q = dict(request.url.params)
            start, size = int(q.get("startAt", 0)), min(int(q.get("maxResults", 50)), 100)
            values = [
                {**p, "self": f"{site['url']}/rest/api/3/project/{p['key']}", "simplified": False,
                 "style": "classic", "avatarUrls": {}}
                for p in PROJECTS
                if "id" not in q or p["id"] in q["id"].split(",")
            ]  # fmt: skip
            page = values[start : start + size]
            body: dict[str, Any] = {
                "isLast": start + size >= len(values),
                "maxResults": size,
                "self": str(request.url),
                "startAt": start,
                "total": len(values),
                "values": page,
            }
            if not body["isLast"]:
                body["nextPage"] = f"{site['url']}/rest/api/3/project/search?startAt={start + size}"
            return _json(200, body)
        if request.method == "GET" and rest.startswith("rest/api/3/issue/createmeta/"):
            project = rest.removeprefix("rest/api/3/issue/createmeta/").removesuffix("/issuetypes")
            if not any(project in (p["id"], p["key"]) for p in PROJECTS):
                return error_collection(400, "The project does not exist.")
            types = [
                {**t, "iconUrl": f"{site['url']}/images/icons/issuetypes/{t['id']}.png",
                 "self": f"{site['url']}/rest/api/3/issueType/{t['id']}"}
                for t in ISSUE_TYPES
            ]  # fmt: skip
            return _json(
                200, {"issueTypes": types, "maxResults": 50, "startAt": 0, "total": len(types)}
            )
        if request.method == "POST" and rest == "rest/api/3/issue":
            if "write:jira-work" not in grant.scope.split():
                return error_collection(401, "Unauthorized; scope does not match")
            return self._create(json.loads(request.content), site)
        return error_collection(404, "Not found")

    def _create(self, body: dict[str, Any], site: dict[str, Any]) -> httpx.Response:
        fields = body.get("fields") or {}
        problems = check_adf(fields.get("description"))
        summary = fields.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            return _json(
                400,
                {
                    "errorMessages": [],
                    "errors": {"summary": "You must specify a summary of the issue."},
                },
            )
        if len(summary) >= 255:
            return _json(
                400,
                {
                    "errorMessages": [],
                    "errors": {"summary": "Summary must be less than 255 characters."},
                },
            )
        if problems:
            return _json(400, {"errorMessages": [], "errors": {"description": "; ".join(problems)}})
        project = (fields.get("project") or {}).get("id")
        kind = (fields.get("issuetype") or {}).get("id")
        known = next((p for p in PROJECTS if p["id"] == project), None)
        if known is None or not any(t["id"] == kind for t in ISSUE_TYPES):
            return _json(
                400, {"errorMessages": [], "errors": {"project": "valid project is required"}}
            )
        number = 20 + len(self.issues) + 1
        issue_id = str(10000 + number)
        self.issues.append({"id": issue_id, "key": f"{known['key']}-{number}", "fields": fields})
        return _json(
            201,
            {"id": issue_id, "key": f"{known['key']}-{number}",
             "self": f"{site['url']}/rest/api/3/issue/{issue_id}"},
        )  # fmt: skip

    # --- the transport -------------------------------------------------------------------------

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.host}{request.url.path}")
        if self.before is not None:
            answer = await self.before(request)
            if answer is not None:
                return answer
        for suffix, error in list(self.network.items()):
            if request.url.path.endswith(suffix):
                del self.network[suffix]
                raise error("fake network failure", request=request)
        for suffix, queue in self.scripted.items():
            if request.url.path.endswith(suffix) and queue:
                return queue.pop(0)
        if request.url.host == "auth.atlassian.com" and request.url.path == "/oauth/token":
            assert request.headers["content-type"].startswith("application/json")
            return self._token(json.loads(request.content))
        if request.url.host != "api.atlassian.com":
            return error_collection(404, "unknown host")
        grant = self._bearer(request)
        if grant is None:
            return error_collection(401, "Client must be authenticated to access this resource.")
        return self._api(request, grant)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def installed(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAtlassian]:
    """The feature on, the app configured with the fake's client, and the fake answering
    every Atlassian request (a test module's ``jira`` fixture)."""
    from cloudoptics.integrations.jira import client
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "jira_issues", True)
    monkeypatch.setattr(settings, "jira_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "jira_client_secret", SecretStr(CLIENT_SECRET))
    fake = FakeAtlassian(redirect_uri=settings.jira_callback_url)
    client.set_transport(fake.transport())
    yield fake
    client.set_transport(None)


def rate_limited(retry_after: int = 30) -> httpx.Response:
    return httpx.Response(
        429,
        json={"errorMessages": ["Rate limit exceeded."], "errors": {}},
        headers={
            "Retry-After": str(retry_after),
            "X-RateLimit-Reset": "2026-12-25T15:00:00Z",
            "RateLimit-Reason": "jira-burst-based",
        },
    )


# --- the fake's own reading of the ADF rules (independent of cloudoptics.integrations) -------


def check_adf(doc: Any) -> list[str]:
    """The documented node rules, written separately from the builder's checker."""
    if not isinstance(doc, dict) or doc.get("type") != "doc" or doc.get("version") != 1:
        return ["the root must be a doc of version 1"]
    out: list[str] = []

    def inline(n: Any) -> None:
        if n.get("type") != "text" or not isinstance(n.get("text"), str) or n["text"] == "":
            out.append("text must not be empty")
        for m in n.get("marks", []):
            if m.get("type") == "link" and not str((m.get("attrs") or {}).get("href", "")):
                out.append("a link needs href")

    def block(n: Any) -> None:
        t = n.get("type")
        if t in ("paragraph", "heading"):
            if t == "heading" and not 1 <= int((n.get("attrs") or {}).get("level", 0)) <= 6:
                out.append("heading level 1-6")
            for c in n.get("content", []):
                inline(c)
        elif t == "bulletList":
            items = n.get("content") or []
            if not items:
                out.append("bulletList needs listItem nodes")
            for item in items:
                kids = item.get("content") or []
                if item.get("type") != "listItem" or not kids or kids[0].get("type") != "paragraph":
                    out.append("listItem starts with a paragraph")
                for k in kids:
                    block(k)
        else:
            out.append(f"unexpected block {t}")

    for b in doc.get("content", []):
        block(b)
    return out
