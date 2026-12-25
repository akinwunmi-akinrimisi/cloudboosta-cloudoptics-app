"""The Atlassian requests (ADR-033 §2-§4) against the fake Atlassian, which copies the documented
shapes: the authorization URL, the code exchange, the renewal (rotating refresh tokens), the
accessible sites, projects, issue types and Create issue, and how each failure is classed
(refused, unauthorized, rate limited with Retry-After, unavailable before sending, unconfirmed
after a write may have been received). No database."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from fake_jira import (
    CLIENT_ID,
    CLIENT_SECRET,
    CLOUD_ID,
    OTHER_CLOUD_ID,
    SITE_URL,
    FakeAtlassian,
    error_collection,
    parse,
    rate_limited,
)
from pydantic import SecretStr

from cloudoptics.integrations.jira import client
from cloudoptics.integrations.jira.client import JiraError
from cloudoptics.platform.settings import get_settings


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAtlassian]:
    settings = get_settings()
    monkeypatch.setattr(settings, "jira_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "jira_client_secret", SecretStr(CLIENT_SECRET))
    atlassian = FakeAtlassian(redirect_uri=settings.jira_callback_url)
    client.set_transport(atlassian.transport())
    yield atlassian
    client.set_transport(None)


async def _grant(fake: FakeAtlassian) -> client.Grant:
    back = fake.authorize(client.authorize_url("s" * 43))
    return await client.exchange(back["code"])


def test_the_authorization_url_has_the_documented_parameters_and_least_scopes(fake) -> None:  # type: ignore[no-untyped-def]
    path, q = parse(client.authorize_url("state-value-0123456789"))
    assert path == "/authorize"
    assert q == {
        "audience": "api.atlassian.com",
        "client_id": CLIENT_ID,
        "scope": "read:jira-work write:jira-work offline_access",
        "redirect_uri": get_settings().jira_callback_url,
        "state": "state-value-0123456789",
        "response_type": "code",
        "prompt": "consent",
    }
    # Least privilege (ADR-033 §3): no user, configuration or admin scopes.
    assert set(client.SCOPES) == {"read:jira-work", "write:jira-work", "offline_access"}


async def test_exchange_and_renewal_rotate_the_refresh_token(fake) -> None:  # type: ignore[no-untyped-def]
    first = await _grant(fake)
    assert first.access and first.refresh and first.scope.split() == list(client.SCOPES)
    second = await client.refresh(first.refresh)
    assert second.refresh != first.refresh and second.access != first.access
    # The old refresh token still works inside the 10-minute reuse interval, not after it.
    fake.now += client_reuse()
    with pytest.raises(JiraError) as refused:
        await client.refresh(first.refresh)
    assert refused.value.kind == "grant_gone" and refused.value.code == "invalid_grant"


def client_reuse():  # type: ignore[no-untyped-def]
    from fake_jira import REUSE_INTERVAL

    return REUSE_INTERVAL * 1.5


async def test_an_answer_without_a_refresh_token_is_refused(fake) -> None:  # type: ignore[no-untyped-def]
    fake.scripted["/oauth/token"] = [
        httpx.Response(
            200, json={"access_token": "eyJ" + "a" * 60, "expires_in": 3600, "scope": "x"}
        )
    ]
    with pytest.raises(JiraError) as err:
        await client.exchange("code")
    assert err.value.kind == "bad_answer" and err.value.code == "no_refresh_token"


async def test_token_failures_are_classed(fake) -> None:  # type: ignore[no-untyped-def]
    fake.scripted["/oauth/token"] = [
        httpx.Response(
            403,
            json={
                "error": "invalid_grant",
                "error_description": "Unknown or invalid refresh token.",
            },
        ),
        httpx.Response(503, text="maintenance"),
        httpx.Response(429, headers={"Retry-After": "12"}),
    ]
    kinds = []
    for _ in range(3):
        with pytest.raises(JiraError) as err:
            await client.refresh("rt_" + "x" * 40)
        kinds.append((err.value.kind, err.value.code, err.value.retry_after))
    assert kinds == [
        ("grant_gone", "invalid_grant", None),
        ("unavailable", "http_503", None),
        ("rate_limited", "http_429", 12),
    ]
    fake.network["/oauth/token"] = httpx.ConnectError
    with pytest.raises(JiraError) as err:
        await client.refresh("rt_" + "x" * 40)
    assert err.value.kind == "unavailable" and err.value.code == "network_ConnectError"


async def test_sites_keep_only_jira_sites_with_a_safe_address(fake) -> None:  # type: ignore[no-untyped-def]
    grant = await _grant(fake)
    fake.scripted["/accessible-resources"] = [
        httpx.Response(
            200,
            json=[
                {
                    "id": CLOUD_ID,
                    "name": "Site name",
                    "url": SITE_URL,
                    "scopes": ["write:jira-work", "read:jira-work"],
                    "avatarUrl": "https://a/x.png",
                },
                # Jira Service Management only (no write:jira-work): not a site we create issues in.
                {
                    "id": OTHER_CLOUD_ID,
                    "name": "Desk",
                    "url": "https://desk.atlassian.net",
                    "scopes": ["read:servicedesk-request"],
                    "avatarUrl": "https://a/y.png",
                },
                {"id": "bad/../id", "name": "X", "url": SITE_URL, "scopes": ["write:jira-work"]},
                {
                    "id": "a1",
                    "name": "Plain",
                    "url": "http://plain.atlassian.net",
                    "scopes": ["write:jira-work"],
                },
                {
                    "id": "a2",
                    "name": "User",
                    "url": "https://u:p@x.atlassian.net",
                    "scopes": ["write:jira-work"],
                },
                {
                    "id": "a3",
                    "name": "Path",
                    "url": "https://x.atlassian.net/evil",
                    "scopes": ["write:jira-work"],
                },
                {
                    "id": CLOUD_ID,
                    "name": "Duplicate",
                    "url": SITE_URL,
                    "scopes": ["write:jira-work"],
                },
            ],
        )
    ]
    sites = await client.sites(grant.access)
    assert [(s.id, s.name, s.url) for s in sites] == [(CLOUD_ID, "Site name", SITE_URL)]


async def test_projects_page_through_and_issue_types_leave_out_subtasks(fake) -> None:  # type: ignore[no-untyped-def]
    grant = await _grant(fake)
    projects = await client.projects(grant.access, CLOUD_ID, page_size=1)
    assert [(p.id, p.key, p.name) for p in projects] == [
        ("10000", "EX", "Example"),
        ("10001", "ABC", "Alphabetical"),
    ]
    assert sum("project/search" in c for c in fake.calls) == 2
    one = await client.projects(grant.access, CLOUD_ID, project_id="10001")
    assert [p.key for p in one] == ["ABC"]
    types = await client.issue_types(grant.access, CLOUD_ID, "10000")
    assert [(t.id, t.name) for t in types] == [("1", "Bug"), ("10002", "Task")]
    with pytest.raises(ValueError):
        await client.projects(grant.access, "../../evil")
    with pytest.raises(ValueError):
        await client.issue_types(grant.access, CLOUD_ID, "10000/../../x")


async def test_create_issue_and_each_failure(fake) -> None:  # type: ignore[no-untyped-def]
    grant = await _grant(fake)
    fields = {
        "project": {"id": "10000"},
        "issuetype": {"id": "10002"},
        "summary": "Delete volume",
        "description": {"type": "doc", "version": 1, "content": []},
    }
    created = await client.create_issue(grant.access, CLOUD_ID, fields)
    assert created.key == "EX-21" and created.id == "10021"
    path = "/rest/api/3/issue"
    fake.scripted[path] = [
        rate_limited(30),
        error_collection(401, "Unauthorized"),
        error_collection(400, "Field 'priority' is required"),
        httpx.Response(500, text="oops"),
        httpx.Response(201, json={"id": "x", "key": "not a key"}),
    ]
    found = []
    for _ in range(5):
        with pytest.raises(JiraError) as err:
            await client.create_issue(grant.access, CLOUD_ID, fields)
        found.append((err.value.kind, err.value.retry_after))
    assert found == [
        ("rate_limited", 30),
        ("unauthorized", None),
        ("refused", None),
        ("unconfirmed", None),  # a 5xx after a write: Jira may have made it
        ("unconfirmed", None),  # 201 with an unreadable answer: made, key unknown
    ]
    fake.network[path] = httpx.ConnectError  # never sent: safe to try again
    with pytest.raises(JiraError) as err:
        await client.create_issue(grant.access, CLOUD_ID, fields)
    assert err.value.kind == "unavailable"
    fake.network[path] = httpx.ReadTimeout  # sent, no answer: may have been made
    with pytest.raises(JiraError) as err:
        await client.create_issue(grant.access, CLOUD_ID, fields)
    assert err.value.kind == "unconfirmed"


def test_retry_after_is_read_as_seconds_within_bounds() -> None:
    assert client.retry_after(httpx.Response(429, headers={"Retry-After": "1847"})) == 1847
    assert client.retry_after(httpx.Response(429, headers={"Retry-After": "0"})) == 1
    assert client.retry_after(httpx.Response(429, headers={"Retry-After": "99999"})) == 3600
    assert client.retry_after(httpx.Response(429, headers={"Retry-After": "soon"})) == 60
    assert client.retry_after(httpx.Response(429)) == 60


async def test_no_token_in_errors_or_reprs(fake) -> None:  # type: ignore[no-untyped-def]
    grant = await _grant(fake)
    assert grant.access not in repr(grant) and grant.refresh not in repr(grant)
    fake.scripted["/oauth/token"] = [
        httpx.Response(403, json={"error": grant.refresh, "error_description": grant.access})
    ]
    with pytest.raises(JiraError) as err:
        await client.refresh(grant.refresh)
    assert grant.refresh not in str(err.value) and grant.access not in str(err.value)
    assert err.value.code == "client_error"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(401, json={"error": "invalid_client"}), "invalid_client"),
        (httpx.Response(400, json={"error": "unauthorized_client"}), "unauthorized_client"),
        (httpx.Response(401, json={"error": "access_denied"}), "access_denied"),
        (httpx.Response(403, json={"error": "access_denied"}), "access_denied"),
        (httpx.Response(400, json={"error": "invalid_request"}), "invalid_request"),
        (httpx.Response(400, text="Bad Request"), "client_error"),
    ],
    ids=["invalid_client", "unauthorized_client", "401", "403-not-invalid_grant", "400", "text"],
)
async def test_only_invalid_grant_says_the_grant_is_gone(fake, answer, code) -> None:  # type: ignore[no-untyped-def]
    """RFC 6749 section 5.2: ``invalid_grant`` is the grant or refresh token being invalid,
    expired or revoked. Every other refusal of the token request is about our client (its id,
    secret or request): the customer's grant is not in question."""
    fake.scripted["/oauth/token"] = [answer, answer]
    with pytest.raises(JiraError) as err:
        await client.refresh("rt_" + "x" * 40)
    assert (err.value.kind, err.value.code) == ("misconfigured", code)
    with pytest.raises(JiraError) as err:
        await client.exchange("a-code")
    assert (err.value.kind, err.value.code) == ("misconfigured", code)
