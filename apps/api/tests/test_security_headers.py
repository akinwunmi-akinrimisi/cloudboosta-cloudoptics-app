"""Every API response carries security headers (OWASP Secure Headers Project; ASVS 4.0.3
14.4), and the API's own documentation is served only in local, test and demo (ASVS 14.3.2).

``main.SecurityHeaders`` adds each header a response does not set itself: a route that
chooses its own ``Cache-Control`` (``no-store`` on exports and staff pages) or its own
``Content-Security-Policy`` (the Azure consent page) keeps it. A response without a
``Cache-Control`` of its own gets ``no-store, max-age=0`` (OWASP Secure Headers Project), or
``private, no-cache`` when it has an ETag, so the ETag revalidation (``platform/conditional.py``:
``private, no-cache``, then ``304``) works as before.
"""

from __future__ import annotations

import base64
import hashlib
import re

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.types import Message, Receive, Scope, Send
from test_conditional import workspace
from test_settings_guard import deployed

from cloudoptics import main
from cloudoptics.providers.azure import routes as azure_routes

EXPECTED = {
    "x-content-type-options": "nosniff",
    "strict-transport-security": "max-age=63072000; includeSubDomains",
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store, max-age=0",
}


def has_headers(headers: object, *, skip: tuple[str, ...] = ()) -> dict[str, str | None]:
    """The security headers that differ from ``EXPECTED`` (empty when all are right)."""
    got = {name: headers.get(name) for name in EXPECTED if name not in skip}  # type: ignore[attr-defined]
    return {k: v for k, v in got.items() if v != EXPECTED[k]}


async def test_success_and_error_responses_carry_the_headers(client: AsyncClient, login) -> None:  # type: ignore[no-untyped-def]
    for path, status in (("/healthz", 200), ("/v1/me", 401), ("/v1/nothing-here", 404)):
        r = await client.get(path)
        assert r.status_code == status, path
        assert has_headers(r.headers) == {}, path
    headers = await login()
    r = await client.get("/v1/me", headers=headers)
    assert r.status_code == 200 and has_headers(r.headers) == {}
    r = await client.post("/v1/tenants", json={"name": ""}, headers=headers)
    assert r.status_code == 422 and has_headers(r.headers) == {}


async def test_a_cors_preflight_carries_them_too(client: AsyncClient) -> None:
    r = await client.options(
        "/v1/me",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert has_headers(r.headers) == {}


async def test_etag_revalidation_keeps_working(client: AsyncClient, login, owner_sql) -> None:  # type: ignore[no-untyped-def]
    tenant, headers, _ = await workspace(client, login, owner_sql)
    path = f"/v1/tenants/{tenant['id']}/costs/summary"
    r = await client.get(path, headers=headers)
    assert r.status_code == 200, r.text
    assert has_headers(r.headers, skip=("cache-control",)) == {}
    assert r.headers["cache-control"] == "private, no-cache"
    again = await client.get(path, headers={**headers, "if-none-match": r.headers["etag"]})
    assert again.status_code == 304
    assert has_headers(again.headers, skip=("cache-control",)) == {}
    assert again.headers["cache-control"] == "private, no-cache"
    assert again.headers["etag"] == r.headers["etag"]


def _answering(headers: list[tuple[bytes, bytes]]) -> main.SecurityHeaders:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"{}"})

    return main.SecurityHeaders(app)


@pytest.mark.parametrize(
    ("own", "expected"),
    [
        ([], "no-store, max-age=0"),
        ([(b"etag", b'W/"1"')], "private, no-cache"),
        ([(b"ETag", b'W/"1"')], "private, no-cache"),
        ([(b"etag", b'W/"1"'), (b"cache-control", b"no-store")], "no-store"),
        ([(b"Cache-Control", b"max-age=60")], "max-age=60"),
    ],
    ids=["none", "etag", "etag-case", "etag-own", "own"],
)
async def test_the_cache_control_a_response_gets(
    own: list[tuple[bytes, bytes]], expected: str
) -> None:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {"type": "http", "path": "/x", "method": "GET", "headers": []}
    await _answering(own)(scope, lambda: None, send)  # type: ignore[arg-type]
    values = [v.decode() for k, v in sent[0]["headers"] if k.lower() == b"cache-control"]
    assert values == [expected]


async def test_a_route_that_sets_its_own_header_keeps_it(client: AsyncClient) -> None:
    r = await client.get("/v1/azure/consent", params={"admin_consent": "True"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"  # the route's own
    assert has_headers(r.headers, skip=("cache-control", "content-security-policy")) == {}


async def test_the_azure_consent_page_allows_only_its_own_style(client: AsyncClient) -> None:
    r = await client.get("/v1/azure/consent", params={"admin_consent": "True"})
    [style] = re.findall(r"<style>(.*?)</style>", r.text, re.S)
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert r.headers["content-security-policy"] == (
        f"default-src 'none'; style-src 'sha256-{digest}'; frame-ancestors 'none'"
    )
    assert "<script" not in r.text
    assert r.headers["content-security-policy"] == azure_routes.CONSENT_CSP


@pytest.mark.parametrize("env", ["staging", "production"])
async def test_hosted_environments_serve_no_api_documentation(
    env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "get_settings", lambda: deployed(env))
    app = main.create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for path in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"):
            r = await c.get(path)
            assert r.status_code == 404, (env, path)
            assert has_headers(r.headers) == {}
        assert (await c.get("/healthz")).status_code == 200


@pytest.mark.parametrize("env", ["local", "test", "demo"])
def test_local_environments_keep_the_documentation(env: str) -> None:
    assert main.docs_urls(env) == {
        "openapi_url": "/openapi.json",
        "docs_url": "/docs",
        "redoc_url": "/redoc",
    }


async def test_the_documentation_pages_load_their_scripts(client: AsyncClient) -> None:
    """In the test app the docs are on: their pages load Swagger UI and ReDoc from a CDN, so the
    API's ``default-src 'none'`` is not sent on them (only there)."""
    for path in ("/docs", "/redoc"):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert "content-security-policy" not in r.headers, path
        assert has_headers(r.headers, skip=("content-security-policy",)) == {}
    r = await client.get("/openapi.json")
    assert r.status_code == 200 and has_headers(r.headers) == {}
