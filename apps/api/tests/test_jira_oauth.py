"""Connect Jira Cloud (ADR-033, PRD v2 4b-JIRA) against the fake Atlassian: the feature flag,
the sign-in state (forged, reused, expired, another admin's, another workspace's), who may
connect, the tokens kept encrypted and never shown, renewal with rotating refresh tokens (two
renewals racing, a refused renewal asking for a new sign-in), several sites, disconnect, and no
database connection held while Atlassian is asked."""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fake_jira import (
    CLIENT_SECRET,
    CLOUD_ID,
    OTHER_CLOUD_ID,
    OTHER_SITE_URL,
    SITE_URL,
    FakeAtlassian,
    installed,
    parse,
)
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from test_data_deletion import member, workspace
from test_outside_calls import NOTHING_HELD, Gate, while_outside

from cloudoptics.audit import log as audit
from cloudoptics.integrations.jira import client, jobs, tokens
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

Sql = Callable[..., list[tuple[Any, ...]]]


@pytest.fixture
def jira(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAtlassian]:
    yield from installed(monkeypatch)


def base(tenant: str) -> str:
    return f"/v1/tenants/{tenant}/integrations/jira"


async def sign_in(
    client_: AsyncClient, tenant: str, headers: dict[str, str], fake: FakeAtlassian
) -> dict[str, str]:
    """Start, then the admin signs in at Atlassian and accepts; the callback's query."""
    r = await client_.post(f"{base(tenant)}/oauth/start", headers=headers)
    assert r.status_code == 201, r.text
    return fake.authorize(r.json()["authorizeUrl"])


async def finish(
    client_: AsyncClient, tenant: str, headers: dict[str, str], back: dict[str, str]
) -> httpx.Response:
    return await client_.post(
        f"{base(tenant)}/oauth/callback",
        json={"code": back["code"], "state": back["state"]},
        headers=headers,
    )


async def connect(
    client_: AsyncClient, tenant: str, headers: dict[str, str], fake: FakeAtlassian
) -> dict[str, Any]:
    r = await finish(client_, tenant, headers, await sign_in(client_, tenant, headers, fake))
    assert r.status_code == 200, r.text
    return dict(r.json())


async def connect_ready(
    client_: AsyncClient, tenant: str, headers: dict[str, str], fake: FakeAtlassian
) -> dict[str, Any]:
    """Connected, with project EX and issue type Task chosen."""
    await connect(client_, tenant, headers, fake)
    r = await client_.put(
        f"{base(tenant)}/target",
        json={"siteId": CLOUD_ID, "projectId": "10000", "issueTypeId": "10002"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["ready"] is True
    return dict(r.json())


def row(owner_sql: Sql, tenant: str) -> dict[str, Any]:
    found = owner_sql(
        "SELECT status, access_enc, refresh_enc, access_expires_at, token_version, last_error, "
        "cloud_id, project_id FROM jira_connection WHERE tenant_id = %s",
        tenant,
    )
    assert found, "no jira_connection row"
    keys = [
        "status",
        "access_enc",
        "refresh_enc",
        "access_expires_at",
        "token_version",
        "last_error",
        "cloud_id",
        "project_id",
    ]
    return dict(zip(keys, found[0], strict=True))


def expire_access(owner_sql: Sql, tenant: str) -> None:
    owner_sql(
        "UPDATE jira_connection SET access_expires_at = now() - interval '1 minute' "
        "WHERE tenant_id = %s",
        tenant,
    )


def audit_actions(owner_sql: Sql, tenant: str) -> list[str]:
    return [
        str(r[0])
        for r in owner_sql(
            "SELECT action FROM audit_log WHERE tenant_id = %s AND action LIKE 'jira.%%' "
            "ORDER BY occurred_at, id",
            tenant,
        )
    ]


# --- the feature flag ------------------------------------------------------------------------


async def test_flag_off_every_route_is_404_and_nothing_calls_atlassian(
    client: AsyncClient, login, jira: FakeAtlassian, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, headers = await workspace(client, login)
    monkeypatch.setattr(get_settings(), "jira_issues", False)
    rec = uuid.uuid4()
    for method, path, body in [
        ("GET", base(tenant), None),
        ("POST", f"{base(tenant)}/oauth/start", None),
        ("POST", f"{base(tenant)}/oauth/callback", {"code": "c", "state": "s" * 43}),
        ("GET", f"{base(tenant)}/projects?site={CLOUD_ID}", None),
        ("GET", f"{base(tenant)}/projects/10000/issue-types?site={CLOUD_ID}", None),
        ("PUT", f"{base(tenant)}/target", {}),
        ("DELETE", base(tenant), None),
        ("GET", f"/v1/tenants/{tenant}/recommendations/{rec}/jira-issue", None),
        ("POST", f"/v1/tenants/{tenant}/recommendations/{rec}/jira-issue", None),
    ]:
        r = await client.request(method, path, json=body, headers=headers)
        assert r.status_code == 404, (method, path, r.text)
        # Without sign-in: the same 401 as any route.
        r = await client.request(method, path, json=body)
        assert r.status_code == 401, (method, path, r.text)
    assert await jobs.send(uuid.UUID(tenant), uuid.uuid4()) == "skipped"
    assert await jobs.sweep() == {"queued": 0, "unconfirmed": 0}
    assert jira.calls == []
    me = await client.get(f"/v1/tenants/{tenant}", headers=headers)
    assert me.json()["jiraIssues"] is False


async def test_not_configured_says_so_and_calls_nothing(
    client: AsyncClient, login, jira: FakeAtlassian, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, headers = await workspace(client, login)
    monkeypatch.setattr(get_settings(), "jira_client_id", "")
    r = await client.get(base(tenant), headers=headers)
    assert r.json() == {
        "configured": False,
        "status": "not_connected",
        "site": None,
        "sites": [],
        "project": None,
        "issueType": None,
        "ready": False,
        "connectedAt": None,
        "connectedBy": None,
        "lastUsedAt": None,
        "accessRefused": False,
    }
    r = await client.post(f"{base(tenant)}/oauth/start", headers=headers)
    assert (r.status_code, r.json()["code"]) == (404, "jira_not_configured")
    assert jira.calls == []


# --- connecting --------------------------------------------------------------------------------


async def test_connect_choose_a_project_and_issue_type(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    me = await client.get(f"/v1/tenants/{tenant}", headers=headers)
    assert me.json()["jiraIssues"] is True
    status = await connect(client, tenant, headers, jira)
    # One site: chosen at once; no project yet, so not ready.
    assert status["status"] == "connected" and status["ready"] is False
    assert status["site"] == {"id": CLOUD_ID, "name": "Site name", "url": SITE_URL}
    assert status["project"] is None
    stored = row(owner_sql, tenant)
    assert stored["status"] == "connected" and stored["token_version"] == 1

    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == [
        {"id": "10000", "key": "EX", "name": "Example"},
        {"id": "10001", "key": "ABC", "name": "Alphabetical"},
    ]
    r = await client.get(
        f"{base(tenant)}/projects/10000/issue-types", params={"site": CLOUD_ID}, headers=headers
    )
    assert r.json() == [{"id": "1", "name": "Bug"}, {"id": "10002", "name": "Task"}]

    # A project or type Jira does not offer is refused, after asking Jira.
    for target in (
        {"siteId": CLOUD_ID, "projectId": "99999", "issueTypeId": "10002"},
        {"siteId": CLOUD_ID, "projectId": "10000", "issueTypeId": "10003"},  # a subtask
    ):
        r = await client.put(f"{base(tenant)}/target", json=target, headers=headers)
        assert (r.status_code, r.json()["code"]) == (422, "jira_target"), r.text
    r = await client.put(
        f"{base(tenant)}/target",
        json={"siteId": OTHER_CLOUD_ID, "projectId": "10000", "issueTypeId": "10002"},
        headers=headers,
    )
    assert (r.status_code, r.json()["code"]) == (422, "jira_site")

    ready = await client.put(
        f"{base(tenant)}/target",
        json={"siteId": CLOUD_ID, "projectId": "10000", "issueTypeId": "10002"},
        headers=headers,
    )
    assert ready.status_code == 200, ready.text
    assert ready.json()["ready"] is True
    assert ready.json()["project"] == {"id": "10000", "key": "EX", "name": "Example"}
    assert ready.json()["issueType"] == {"id": "10002", "name": "Task"}
    assert audit_actions(owner_sql, tenant) == ["jira.connected", "jira.target_set"]

    # Signing in again keeps the chosen site, project and type (the grant still has the site).
    again = await connect(client, tenant, headers, jira)
    assert again["ready"] is True and again["project"]["key"] == "EX"
    assert row(owner_sql, tenant)["token_version"] == 2
    assert audit_actions(owner_sql, tenant)[-1] == "jira.reconnected"


async def test_several_sites_the_admin_picks_one(
    client: AsyncClient, login, jira: FakeAtlassian
) -> None:
    jira.sites.append(
        {
            "id": OTHER_CLOUD_ID,
            "name": "Second site",
            "url": OTHER_SITE_URL,
            "scopes": ["write:jira-work", "read:jira-work"],
            "avatarUrl": "https://site-admin-avatar-cdn.prod.public.atl-paas.net/avatars/240/rocket.png",
        }
    )
    tenant, headers = await workspace(client, login)
    status = await connect(client, tenant, headers, jira)
    assert status["site"] is None and status["ready"] is False
    assert [s["id"] for s in status["sites"]] == [CLOUD_ID, OTHER_CLOUD_ID]
    r = await client.put(
        f"{base(tenant)}/target",
        json={"siteId": OTHER_CLOUD_ID, "projectId": "10001", "issueTypeId": "1"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["site"]["url"] == OTHER_SITE_URL


async def test_a_grant_without_the_jira_scopes_or_sites_keeps_nothing(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    jira.scripted["/oauth/token"] = [
        httpx.Response(
            200,
            json={
                "access_token": "eyJ" + "a" * 60,
                "refresh_token": "rt_" + "b" * 60,
                "expires_in": 3600,
                "scope": "read:jira-work offline_access",
            },
        )
    ]
    r = await finish(client, tenant, headers, back)
    assert (r.status_code, r.json()["code"]) == (422, "jira_scope")
    jira.sites.clear()
    r = await finish(client, tenant, headers, await sign_in(client, tenant, headers, jira))
    assert (r.status_code, r.json()["code"]) == (422, "jira_no_site")
    assert owner_sql("SELECT count(*) FROM jira_connection WHERE tenant_id = %s", tenant) == [(0,)]


async def test_a_refused_code_is_explained(client: AsyncClient, login, jira: FakeAtlassian) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    r = await finish(client, tenant, headers, {**back, "code": "not-the-code"})
    assert (r.status_code, r.json()["code"]) == (422, "oauth_refused")
    back = await sign_in(client, tenant, headers, jira)
    jira.network["/oauth/token"] = httpx.ConnectError
    r = await finish(client, tenant, headers, back)
    assert (r.status_code, r.json()["code"]) == (503, "jira_unavailable")
    assert r.headers["retry-after"] == "30"


# --- the sign-in state ------------------------------------------------------------------------


def _token_requests(fake: FakeAtlassian) -> int:
    return sum(1 for c in fake.calls if c.endswith("/oauth/token"))


async def test_a_forged_state_is_refused_before_any_token_request(
    client: AsyncClient, login, jira: FakeAtlassian
) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    r = await finish(client, tenant, headers, {**back, "state": secrets.token_urlsafe(32)})
    assert (r.status_code, r.json()["code"]) == (400, "oauth_state")
    assert _token_requests(jira) == 0


async def test_a_state_works_once(client: AsyncClient, login, jira: FakeAtlassian) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    assert (await finish(client, tenant, headers, back)).status_code == 200
    r = await finish(client, tenant, headers, back)
    assert (r.status_code, r.json()["code"]) == (400, "oauth_state")
    assert _token_requests(jira) == 1


async def test_a_failed_exchange_still_uses_the_state_up(
    client: AsyncClient, login, jira: FakeAtlassian
) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    jira.network["/oauth/token"] = httpx.ConnectError
    assert (await finish(client, tenant, headers, back)).status_code == 503
    r = await finish(client, tenant, headers, back)
    assert (r.status_code, r.json()["code"]) == (400, "oauth_state")


async def test_an_expired_state_is_refused(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    owner_sql(
        "UPDATE oauth_state SET expires_at = now() - interval '1 second' "
        "WHERE tenant_id = %s AND provider = 'jira'",
        tenant,
    )
    r = await finish(client, tenant, headers, back)
    assert (r.status_code, r.json()["code"]) == (400, "oauth_state")
    assert _token_requests(jira) == 0


async def test_another_admins_state_is_refused(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    other_admin = await member(client, login, owner_sql, tenant, "admin")
    back = await sign_in(client, tenant, headers, jira)
    r = await finish(client, tenant, other_admin, back)
    assert (r.status_code, r.json()["code"]) == (400, "oauth_state")
    # Still unused: its own admin finishes the sign-in.
    assert (await finish(client, tenant, headers, back)).status_code == 200


async def test_a_callback_for_another_workspace_is_refused(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    second = await client.post(
        "/v1/tenants", json={"name": "Second Ltd", "countryCode": "NG"}, headers=headers
    )
    assert second.status_code == 201, second.text
    other = second.json()["id"]
    back = await sign_in(client, tenant, headers, jira)
    r = await finish(client, other, headers, back)
    assert (r.status_code, r.json()["code"]) == (400, "oauth_state")
    assert owner_sql("SELECT count(*) FROM jira_connection WHERE tenant_id = %s", other) == [(0,)]
    assert _token_requests(jira) == 0
    assert (await finish(client, tenant, headers, back)).status_code == 200


async def test_only_admins_connect_and_choose(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    calls = len(jira.calls)
    for role in ("member", "viewer"):
        who = await member(client, login, owner_sql, tenant, role)
        for method, path, body in [
            ("POST", f"{base(tenant)}/oauth/start", None),
            ("POST", f"{base(tenant)}/oauth/callback", {"code": "c", "state": "s" * 43}),
            ("GET", f"{base(tenant)}/projects?site={CLOUD_ID}", None),
            ("GET", f"{base(tenant)}/projects/10000/issue-types?site={CLOUD_ID}", None),
            (
                "PUT",
                f"{base(tenant)}/target",
                {"siteId": CLOUD_ID, "projectId": "10000", "issueTypeId": "10002"},
            ),
            ("DELETE", base(tenant), None),
        ]:
            r = await client.request(method, path, json=body, headers=who)
            assert r.status_code == 403, (role, method, path, r.text)
        # Everyone in the workspace may see whether Jira is set up.
        assert (await client.get(base(tenant), headers=who)).status_code == 200
    stranger = await login()
    assert (await client.get(base(tenant), headers=stranger)).status_code == 404
    assert len(jira.calls) == calls


# --- renewal --------------------------------------------------------------------------------------


async def test_a_due_token_is_renewed_and_the_refresh_token_rotated(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    first = jira.live_refresh_tokens()
    assert len(first) == 1
    before = row(owner_sql, tenant)
    expire_access(owner_sql, tenant)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert r.status_code == 200, r.text
    after = row(owner_sql, tenant)
    assert after["token_version"] == before["token_version"] + 1
    assert after["access_enc"] != before["access_enc"]
    assert after["refresh_enc"] != before["refresh_enc"]
    # The refresh token used is spent; the stored one is the new one.
    assert first[0] not in jira.live_refresh_tokens()
    assert len(jira.live_refresh_tokens()) == 1
    # Not due: no renewal.
    calls = _token_requests(jira)
    await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert _token_requests(jira) == calls


async def test_a_renewal_counts_as_use(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    """Atlassian ends a grant left unused for 90 days; Settings shows when it was last used,
    so a renewal moves that time (and a call with a valid token does not need to)."""
    tenant, headers = await workspace(client, login)
    await connect_ready(client, tenant, headers, jira)
    owner_sql(
        "UPDATE jira_connection SET last_used_at = now() - interval '30 days' WHERE tenant_id = %s",
        tenant,
    )

    def used_days_ago() -> int:
        return int(
            owner_sql(
                "SELECT extract(day FROM now() - last_used_at) FROM jira_connection "
                "WHERE tenant_id = %s",
                tenant,
            )[0][0]
        )

    assert used_days_ago() == 30
    expire_access(owner_sql, tenant)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert r.status_code == 200, r.text
    assert used_days_ago() == 0


async def test_a_401_forces_one_renewal(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    jira.access.clear()  # Atlassian no longer accepts the access token
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert r.status_code == 200, r.text
    assert row(owner_sql, tenant)["token_version"] == 2


async def test_a_refused_renewal_asks_for_a_new_sign_in(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect_ready(client, tenant, headers, jira)
    jira.refused_refresh.update(jira.live_refresh_tokens())
    expire_access(owner_sql, tenant)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (409, "jira_reconnect"), r.text
    stored = row(owner_sql, tenant)
    assert stored["status"] == "reconnect" and stored["last_error"] == "refresh_refused"
    assert stored["access_enc"] is None and stored["refresh_enc"] is None
    assert audit_actions(owner_sql, tenant)[-1] == "jira.reconnect_needed"
    status = (await client.get(base(tenant), headers=headers)).json()
    assert status["status"] == "reconnect" and status["ready"] is False
    # Nothing goes on with refused tokens: no more Atlassian calls until a new sign-in.
    calls = len(jira.calls)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (409, "jira_reconnect")
    assert len(jira.calls) == calls
    # A new sign-in mends it, keeping the target.
    again = await connect(client, tenant, headers, jira)
    assert again["status"] == "connected" and again["ready"] is True


async def test_renewal_unavailable_keeps_the_tokens(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    before = row(owner_sql, tenant)
    expire_access(owner_sql, tenant)
    jira.scripted["/oauth/token"] = [httpx.Response(503, text="maintenance")]
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (503, "jira_unavailable")
    after = row(owner_sql, tenant)
    assert after["status"] == "connected"
    assert after["refresh_enc"] == before["refresh_enc"]
    assert after["token_version"] == before["token_version"]


def platform_signals(owner_sql: Sql) -> list[tuple[Any, ...]]:
    """The staff-visible rows about Cloudoptics' own Atlassian app (platform audit chain)."""
    return owner_sql(
        "SELECT action, after::text FROM audit_log WHERE tenant_id IS NULL "
        "AND action = 'jira.client_refused' ORDER BY occurred_at, id"
    )


@pytest.mark.parametrize(
    "answer",
    [
        None,  # the fake's own answer to a wrong client secret
        httpx.Response(401, json={"error": "invalid_client"}),
        httpx.Response(400, json={"error": "unauthorized_client"}),
        httpx.Response(403, json={"error": "access_denied"}),
    ],
    ids=["wrong-secret", "invalid_client", "unauthorized_client", "403-not-invalid_grant"],
)
async def test_our_own_client_refused_keeps_the_customers_grant(
    client: AsyncClient,
    login,
    jira: FakeAtlassian,
    owner_sql: Sql,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: httpx.Response | None,
) -> None:
    """A client secret rotated in Atlassian's console before the deploy (or any refusal of our
    client) is not the customer revoking the grant: the tokens stay, the connection stays usable
    for a later try, and staff are told. Only a 403 (it may be a grant Atlassian ended without
    saying invalid_grant) also makes Settings ask an admin to connect again; a 401 or 400 is our
    own client (RFC 6749 §5.2 invalid_client), so no admin is asked."""
    tenant, headers = await workspace(client, login)
    await connect_ready(client, tenant, headers, jira)
    before = row(owner_sql, tenant)
    expire_access(owner_sql, tenant)
    tokens.forget_config_signals()
    if answer is None:
        monkeypatch.setattr(get_settings(), "jira_client_secret", SecretStr("rotated-not-deployed"))
    else:
        jira.scripted["/oauth/token"] = [answer]
    with caplog.at_level(logging.WARNING):
        r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (503, "jira_unavailable"), r.text
    refused = answer is not None and answer.status_code == 403
    after = row(owner_sql, tenant)
    assert after["status"] == "connected"
    assert after["last_error"] == ("access_refused" if refused else None)
    assert after["refresh_enc"] == before["refresh_enc"]
    assert after["access_enc"] == before["access_enc"]
    assert after["token_version"] == before["token_version"]
    assert "jira.reconnect_needed" not in audit_actions(owner_sql, tenant)
    shown = (await client.get(base(tenant), headers=headers)).json()
    assert (shown["status"], shown["accessRefused"], shown["ready"]) == ("connected", refused, True)
    [(action, after_json)] = platform_signals(owner_sql)[-1:]
    assert action == "jira.client_refused"
    assert '"where": "renewal"' in after_json and '"kind": "misconfigured"' in after_json
    # The log line is fixed text with the kind and status: no secret, no token, no body.
    lines = [m.getMessage() for m in caplog.records if "client refused" in m.getMessage()]
    assert lines and all("rotated-not-deployed" not in line for line in lines)
    for value in [*jira.all_tokens(), CLIENT_SECRET, "rotated-not-deployed"]:
        assert value not in caplog.text and value not in after_json
    # Fixed (the secret deployed, or Atlassian's answer back to normal): it works again, with
    # the same grant.
    monkeypatch.setattr(get_settings(), "jira_client_secret", SecretStr(CLIENT_SECRET))
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert r.status_code == 200, r.text
    fixed = row(owner_sql, tenant)
    assert fixed["token_version"] == before["token_version"] + 1 and fixed["last_error"] is None
    assert (await client.get(base(tenant), headers=headers)).json()["accessRefused"] is False


async def test_a_sign_in_refused_for_our_client_says_so_and_tells_staff(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    tokens.forget_config_signals()
    monkeypatch.setattr(get_settings(), "jira_client_secret", SecretStr("rotated-not-deployed"))
    r = await finish(client, tenant, headers, back)
    assert (r.status_code, r.json()["code"]) == (503, "jira_unavailable"), r.text
    assert owner_sql("SELECT count(*) FROM jira_connection WHERE tenant_id = %s", tenant)[0][0] == 0
    [(_, after_json)] = platform_signals(owner_sql)[-1:]
    assert '"where": "sign_in"' in after_json
    # A code Atlassian refused (invalid_grant) is the person's sign-in, not our client.
    jira.scripted["/oauth/token"] = [
        httpx.Response(403, json={"error": "invalid_grant", "error_description": "Invalid code"})
    ]
    monkeypatch.setattr(get_settings(), "jira_client_secret", SecretStr(CLIENT_SECRET))
    r = await finish(client, tenant, headers, await sign_in(client, tenant, headers, jira))
    assert (r.status_code, r.json()["code"]) == (422, "oauth_refused"), r.text


async def test_a_grant_atlassian_refuses_without_invalid_grant_asks_for_a_new_sign_in(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    """Atlassian documents 403 invalid_grant for an ended refresh token, but people report
    403 unauthorized_client "refresh_token is invalid" too. Only invalid_grant ends a grant
    (RFC 6749 §5.2), so the tokens stay, and Settings says Jira is refusing the access: an admin
    signs in again over the connection, without disconnecting first."""
    tenant, headers = await workspace(client, login)
    await connect_ready(client, tenant, headers, jira)
    before = row(owner_sql, tenant)
    tokens.forget_config_signals()
    dead = httpx.Response(
        403, json={"error": "unauthorized_client", "error_description": "refresh_token is invalid"}
    )
    jira.scripted["/oauth/token"] = [dead]
    expire_access(owner_sql, tenant)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (503, "jira_unavailable"), r.text
    assert jira.scripted["/oauth/token"] == []
    kept = row(owner_sql, tenant)
    assert (kept["status"], kept["last_error"]) == ("connected", "access_refused")
    assert kept["refresh_enc"] == before["refresh_enc"]
    shown = (await client.get(base(tenant), headers=headers)).json()
    assert (shown["status"], shown["accessRefused"]) == ("connected", True)
    again = await connect(client, tenant, headers, jira)
    assert (again["status"], again["accessRefused"], again["ready"]) == ("connected", False, True)
    fresh = row(owner_sql, tenant)
    assert fresh["last_error"] is None and fresh["refresh_enc"] != before["refresh_enc"]
    assert audit_actions(owner_sql, tenant)[-1] == "jira.reconnected"


async def test_a_mark_that_cannot_be_stored_still_answers_try_later_and_tells_staff(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    """Storing the access_refused mark is best effort: if it fails, the person still gets 503
    with Retry-After 300 and staff get their one signal (the mark never hides the error it
    reports)."""
    tenant, headers = await workspace(client, login)
    await connect_ready(client, tenant, headers, jira)
    tokens.forget_config_signals()
    monkeypatch.setattr(tokens, "MARK_REFUSED", text("SELECT no_such_column FROM jira_connection"))
    jira.scripted["/oauth/token"] = [httpx.Response(403, json={"error": "unauthorized_client"})]
    signals = len(platform_signals(owner_sql))
    expire_access(owner_sql, tenant)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
    assert (r.status_code, r.headers.get("retry-after")) == (503, "300"), r.text
    assert r.json()["code"] == "jira_unavailable"
    assert len(platform_signals(owner_sql)) == signals + 1
    kept = row(owner_sql, tenant)
    assert (kept["status"], kept["last_error"]) == ("connected", None)


async def test_staff_are_told_once_per_place_every_15_minutes(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    """Every refused call answers 503 with Retry-After 300, but staff get one signal per place
    (renewal, sign-in) per CONFIG_SIGNAL_EVERY_S, not one per call."""
    tenant, headers = await workspace(client, login)
    await connect_ready(client, tenant, headers, jira)
    tokens.forget_config_signals()
    monkeypatch.setattr(get_settings(), "jira_client_secret", SecretStr("rotated-not-deployed"))
    signals = len(platform_signals(owner_sql))
    for _ in range(3):
        expire_access(owner_sql, tenant)
        r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=headers)
        assert (r.status_code, r.headers.get("retry-after")) == (503, "300"), r.text
    assert len(platform_signals(owner_sql)) == signals + 1
    # Another place signals on its own.
    r = await finish(client, tenant, headers, await sign_in(client, tenant, headers, jira))
    assert r.status_code == 503, r.text
    assert len(platform_signals(owner_sql)) == signals + 2


async def _source(tenant: str) -> tokens.TokenSource:
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, tenant_id=uuid.UUID(tenant))
        conn = await tokens.read(s)
    assert conn is not None
    return tokens.TokenSource(conn, request=False)


async def test_two_renewals_racing_store_one_pair_and_both_work(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    expire_access(owner_sql, tenant)
    one, two = await _source(tenant), await _source(tenant)
    first, second = await asyncio.gather(one.access(), two.access())
    assert first != second
    # Both new access tokens work at Atlassian (within the reuse interval).
    assert first in jira.access and second in jira.access
    # One renewal is stored over version 1; the other lost the compare-and-set.
    stored = row(owner_sql, tenant)
    assert stored["token_version"] == 2 and stored["status"] == "connected"
    winner = await _source(tenant)
    assert await winner.access() in (first, second)


async def test_a_refusal_after_another_renewal_stored_newer_tokens_uses_them(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    expire_access(owner_sql, tenant)
    stale = await _source(tenant)  # read before the other renewal
    fresh = await _source(tenant)
    renewed = await fresh.access()
    # The old refresh token is now refused (past the reuse interval, say).
    jira.refused_refresh.update(t for t in jira.refresh if t not in jira.live_refresh_tokens())
    token = await stale.access()
    assert token == renewed  # the newer stored tokens, not a reconnect
    assert row(owner_sql, tenant)["status"] == "connected"


async def test_a_refusal_after_another_renewal_stored_newer_tokens_marks_nothing(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    """A renewal refused without invalid_grant marks only the version it renewed: newer tokens
    another renewal stored meanwhile are not shown as refused."""
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    expire_access(owner_sql, tenant)
    stale = await _source(tenant)  # read before the other renewal
    await (await _source(tenant)).access()
    tokens.forget_config_signals()
    jira.scripted["/oauth/token"] = [httpx.Response(403, json={"error": "unauthorized_client"})]
    with pytest.raises(tokens.client.JiraError):
        await stale.access()
    stored = row(owner_sql, tenant)
    assert (stored["status"], stored["last_error"], stored["token_version"]) == (
        "connected",
        None,
        2,
    )


# --- disconnect -----------------------------------------------------------------------------------


async def test_disconnect_deletes_the_tokens(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    calls = len(jira.calls)
    r = await client.delete(base(tenant), headers=headers)
    assert r.status_code == 204, r.text
    # Atlassian documents no revocation for 3LO apps: nothing is called.
    assert len(jira.calls) == calls
    assert owner_sql("SELECT count(*) FROM jira_connection WHERE tenant_id = %s", tenant) == [(0,)]
    assert audit_actions(owner_sql, tenant)[-1] == "jira.disconnected"
    assert (await client.get(base(tenant), headers=headers)).json()["status"] == "not_connected"
    r = await client.delete(base(tenant), headers=headers)
    assert (r.status_code, r.json()["code"]) == (404, "jira_not_connected")


# --- secrets ---------------------------------------------------------------------------------


async def test_no_token_or_secret_leaves(
    client: AsyncClient,
    login,
    jira: FakeAtlassian,
    owner_sql: Sql,
    caplog: pytest.LogCaptureFixture,
    database: dict[str, str],
) -> None:
    caplog.set_level(logging.DEBUG)
    tenant, headers = await workspace(client, login)
    bodies = [json for json in [await connect(client, tenant, headers, jira)]]
    expire_access(owner_sql, tenant)
    for path in (f"{base(tenant)}/projects?site={CLOUD_ID}", base(tenant)):
        bodies.append((await client.get(path, headers=headers)).text)
    jira.refused_refresh.update(jira.live_refresh_tokens())
    expire_access(owner_sql, tenant)
    bodies.append(
        (await client.get(f"{base(tenant)}/projects?site={CLOUD_ID}", headers=headers)).text
    )
    secrets_ = [*jira.all_tokens(), CLIENT_SECRET]
    assert len(secrets_) >= 5
    seen = "\n".join(
        [
            *(str(b) for b in bodies),
            caplog.text,
            *(str(r) for r in owner_sql("SELECT * FROM audit_log WHERE tenant_id = %s", tenant)),
            *(
                str(r)
                for r in owner_sql(
                    "SELECT id, status, sites, cloud_id, site_name, site_url, scope, "
                    "last_error FROM jira_connection WHERE tenant_id = %s",
                    tenant,
                )
            ),
        ]
    )
    for value in secrets_:
        assert value not in seen
    # Each token is stored only encrypted.
    stored = owner_sql(
        "SELECT access_enc, refresh_enc FROM jira_connection WHERE tenant_id = %s", tenant
    )
    for ciphertext in (c for r in stored for c in r if c is not None):
        for value in secrets_:
            assert value.encode() not in bytes(ciphertext)


def test_a_ciphertext_opens_only_as_its_own_connection_and_kind() -> None:
    from cloudoptics.connectors.crypto import get_encryptor

    enc = get_encryptor()
    tenant, other_tenant, conn, other = (uuid.uuid4() for _ in range(4))
    sealed = tokens.seal(enc, tenant, conn, "refresh", "rt_secret_value")
    assert tokens.unseal(enc, tenant, conn, "refresh", sealed) == "rt_secret_value"
    for args in (
        (tenant, conn, "access"),
        (tenant, other, "refresh"),
        (other_tenant, conn, "refresh"),
    ):
        with pytest.raises(tokens.TokenSealError):
            tokens.unseal(enc, args[0], args[1], args[2], sealed)  # type: ignore[arg-type]
    assert "rt_secret_value" not in repr(tokens.TokenSealError())


# --- no connection held during the outside calls (ADR-029 §8) ------------------------------------


async def test_the_sign_in_holds_no_database_connection_while_atlassian_answers(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    back = await sign_in(client, tenant, headers, jira)
    gate = Gate(calls=1)

    async def stop_at_token(request: httpx.Request) -> None:
        if request.url.path == "/oauth/token":
            await gate.astop()

    jira.before = stop_at_token
    call = asyncio.ensure_future(finish(client, tenant, headers, back))
    seen = await while_outside(gate, owner_sql)
    r = await call
    assert r.status_code == 200, r.text
    assert seen == NOTHING_HELD
    # The state was used up (committed) before Atlassian was asked.
    assert owner_sql(
        "SELECT used_at IS NOT NULL FROM oauth_state WHERE tenant_id = %s AND provider = 'jira'",
        tenant,
    ) == [(True,)]


async def test_choosing_the_target_holds_no_database_connection(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, headers = await workspace(client, login)
    await connect(client, tenant, headers, jira)
    gate = Gate(calls=1)

    async def stop_at_createmeta(request: httpx.Request) -> None:
        if request.url.path.endswith("/issuetypes"):
            await gate.astop()

    jira.before = stop_at_createmeta
    call = asyncio.ensure_future(
        client.put(
            f"{base(tenant)}/target",
            json={"siteId": CLOUD_ID, "projectId": "10000", "issueTypeId": "10002"},
            headers=headers,
        )
    )
    seen = await while_outside(gate, owner_sql)
    assert (await call).status_code == 200
    assert seen == NOTHING_HELD


def test_the_callback_url_is_the_web_page_and_exact() -> None:
    settings = get_settings()
    assert settings.jira_callback_url == f"{settings.app_url.rstrip('/')}/settings/jira/callback"
    _, q = parse(client.authorize_url("x" * 43))
    assert q["redirect_uri"] == settings.jira_callback_url


# --- the admin who connected Jira leaves ----------------------------------------------------


async def user_id(client_: AsyncClient, headers: dict[str, str]) -> str:
    return str((await client_.get("/v1/me", headers=headers)).json()["id"])


@pytest.mark.parametrize("how", ["removed", "demoted"])
async def test_when_the_admin_who_connected_jira_leaves_its_access_ends(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, how: str
) -> None:
    """The grant is that admin's Atlassian account: once they leave the workspace or stop
    being an admin, Cloudoptics stops using it (tokens deleted, a new sign-in asked for), in
    the same transaction as the change."""
    tenant, first = await workspace(client, login)
    await connect_ready(client, tenant, first, jira)
    shown = (await client.get(base(tenant), headers=first)).json()
    assert shown["connectedBy"] == "Test User" and shown["lastUsedAt"] is not None
    second = await member(client, login, owner_sql, tenant, "admin")
    who = await user_id(client, first)
    if how == "removed":
        r = await client.delete(f"/v1/tenants/{tenant}/members/{who}", headers=second)
    else:
        r = await client.patch(
            f"/v1/tenants/{tenant}/members/{who}", json={"role": "member"}, headers=second
        )
    assert r.status_code == 204, r.text
    stored = row(owner_sql, tenant)
    assert stored["status"] == "reconnect" and stored["last_error"] == f"admin_{how}"
    assert stored["access_enc"] is None and stored["refresh_enc"] is None
    assert audit_actions(owner_sql, tenant)[-1] == "jira.reconnect_needed"
    calls = len(jira.calls)
    r = await client.get(f"{base(tenant)}/projects", params={"site": CLOUD_ID}, headers=second)
    assert (r.status_code, r.json()["code"]) == (409, "jira_reconnect")
    assert len(jira.calls) == calls
    # Another admin connects again, with their own Atlassian account.
    again = await connect(client, tenant, second, jira)
    assert again["status"] == "connected" and again["ready"] is True


async def test_other_member_changes_keep_the_connection(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, first = await workspace(client, login)
    await connect_ready(client, tenant, first, jira)
    before = row(owner_sql, tenant)
    other = await member(client, login, owner_sql, tenant, "admin")
    who = await user_id(client, other)
    r = await client.patch(
        f"/v1/tenants/{tenant}/members/{who}", json={"role": "member"}, headers=first
    )
    assert r.status_code == 204, r.text
    r = await client.delete(f"/v1/tenants/{tenant}/members/{who}", headers=first)
    assert r.status_code == 204, r.text
    after = row(owner_sql, tenant)
    assert after["status"] == "connected" and after["token_version"] == before["token_version"]
    assert "jira.reconnect_needed" not in audit_actions(owner_sql, tenant)


@pytest.mark.parametrize("how", ["removed", "demoted"])
async def test_an_admin_who_leaves_during_their_sign_in_connects_nothing(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, how: str
) -> None:
    """The callback checks the role again, locked, in the transaction that stores the grant:
    an admin removed or demoted while Atlassian was answering stores nothing (a member change
    and the save cannot pass each other)."""
    tenant, first = await workspace(client, login)
    second = await member(client, login, owner_sql, tenant, "admin")
    who = await user_id(client, first)
    back = await sign_in(client, tenant, first, jira)
    changed: list[int] = []

    async def change_while_outside(request: httpx.Request) -> None:
        if request.url.path == "/oauth/token" and not changed:
            where = f"/v1/tenants/{tenant}/members/{who}"
            if how == "removed":
                r = await client.delete(where, headers=second)
            else:
                r = await client.patch(where, json={"role": "member"}, headers=second)
            changed.append(r.status_code)

    jira.before = change_while_outside
    r = await finish(client, tenant, first, back)
    jira.before = None
    assert changed == [204]
    assert r.status_code == 403, r.text
    assert owner_sql("SELECT count(*) FROM jira_connection WHERE tenant_id = %s", tenant) == [(0,)]
    assert "jira.connected" not in audit_actions(owner_sql, tenant)
    # The admin who stayed connects with their own account.
    again = await connect(client, tenant, second, jira)
    assert again["status"] == "connected"


def _waiting_on_a_lock(owner_sql: Sql) -> bool:
    return bool(
        owner_sql(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND wait_event_type = 'Lock'"
        )[0][0]
    )


@pytest.mark.timing
async def test_a_removal_while_the_grant_is_being_saved_waits_and_then_ends_it(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    """The other order: the callback has read the role (FOR SHARE) and is saving when the
    admin is removed. The removal waits for the save (its FOR UPDATE on the memberships), then
    ends the grant it finds. Marked timing: the removal is given until it waits on the lock (at
    most 5 s); a slower start only makes the test pass without showing the wait."""
    tenant, first = await workspace(client, login)
    second = await member(client, login, owner_sql, tenant, "admin")
    who = await user_id(client, first)
    back = await sign_in(client, tenant, first, jira)
    saving, go_on = asyncio.Event(), asyncio.Event()
    record = audit.record

    async def held(session: Any, **kw: Any) -> Any:
        if kw.get("action") == "jira.connected":
            saving.set()
            await go_on.wait()
        return await record(session, **kw)

    monkeypatch.setattr(audit, "record", held)
    callback = asyncio.create_task(finish(client, tenant, first, back))
    await asyncio.wait_for(saving.wait(), 30)
    removal = asyncio.create_task(
        client.delete(f"/v1/tenants/{tenant}/members/{who}", headers=second)
    )
    for _ in range(500):
        if removal.done() or _waiting_on_a_lock(owner_sql):
            break
        await asyncio.sleep(0.01)
    go_on.set()
    assert (await callback).status_code == 200
    assert (await removal).status_code == 204
    stored = row(owner_sql, tenant)
    assert (stored["status"], stored["last_error"]) == ("reconnect", "admin_removed")
    assert stored["access_enc"] is None and stored["refresh_enc"] is None
