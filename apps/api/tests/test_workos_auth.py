"""WorkOS AuthKit token verification, with a locally generated key and a fake WorkOS API.

The issuer is compared exactly with the one WorkOS publishes for this client in its OpenID
discovery document (WorkOS AuthKit Sessions: "validate against the exact issuer from this
metadata"; RFC 8725 §3.8), read once and cached; an ``aud`` claim, when a JWT template adds
one, must name this client (RFC 7519 §4.1.3).
"""

import asyncio
import logging
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from starlette.requests import Request

from cloudoptics.identity import auth
from cloudoptics.identity.auth import ProviderError, WorkOSVerifier, build_verifier
from cloudoptics.platform.settings import Settings

CLIENT_ID = "client_01TESTCLIENT"
#: What WorkOS publishes as the issuer: it names the environment's first client, which can
#: differ from this application's (WorkOS AuthKit Sessions, "Access token").
ISSUER = "https://api.workos.com/user_management/client_01ENVIRONMENTFIRST"
DISCOVERY = f"/user_management/{CLIENT_ID}/.well-known/openid-configuration"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def discovery(issuer: str = ISSUER) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "issuer": issuer,
            "jwks_uri": f"https://api.workos.com/sso/jwks/{CLIENT_ID}",
            "authorization_endpoint": "https://api.workos.com/user_management/authorize",
        },
    )


def token(key: Any = KEY, **claims: Any) -> str:
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "sub": "user_01ABC",
        "client_id": CLIENT_ID,
        "sid": "session_01",
        "iat": now,
        "exp": now + 300,
        **claims,
    }
    payload = {k: v for k, v in payload.items() if v is not None}  # None: leave the claim out
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": "k1"})


def verifier(handler: Any = None, *, published: Any = None, **options: Any) -> WorkOSVerifier:
    """A verifier against a fake WorkOS: ``published`` answers the discovery document (the
    issuer above by default) and is recorded in ``v.discovered``; ``handler`` (or a user
    lookup) answers everything else, recorded in ``v.calls``."""
    calls: list[str] = []
    discovered: list[httpx.Request] = []

    def default(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.headers["authorization"] == "Bearer sk_test_key"
        return httpx.Response(
            200,
            json={
                "id": "user_01ABC",
                "email": "ada@example.com",
                "first_name": "Ada",
                "email_verified": True,
            },
        )

    rest = handler or default

    async def route(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            discovered.append(request)
            answer = (published or (lambda _r: discovery()))(request)
            return await answer if asyncio.iscoroutine(answer) else answer
        answer = rest(request)
        return await answer if asyncio.iscoroutine(answer) else answer

    v = WorkOSVerifier(
        CLIENT_ID,
        "sk_test_key",
        http=httpx.AsyncClient(transport=httpx.MockTransport(route)),
        **options,
    )
    v.discovered = discovered  # type: ignore[attr-defined]
    signing = jwt.PyJWK.from_dict(
        {**jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "kid": "k1"}
    )
    v._jwks.get_signing_key_from_jwt = lambda _t: signing  # type: ignore[method-assign]
    v.calls = calls  # type: ignore[attr-defined]
    return v


async def test_valid_token_reads_the_email_from_workos_once() -> None:
    v = verifier()
    claims = await v.verify(token())
    assert (claims.subject, claims.email, claims.name) == (
        "workos|user_01ABC",
        "ada@example.com",
        "Ada",
    )
    await v.verify(token())
    assert v.calls == ["/user_management/users/user_01ABC"]  # type: ignore[attr-defined]


async def test_an_unconfirmed_email_is_read_again_until_confirmed() -> None:
    answers = iter([False, True])

    def handler(request: httpx.Request) -> httpx.Response:
        verified = next(answers, True)
        return httpx.Response(
            200, json={"id": "user_01ABC", "email": "ada@example.com", "email_verified": verified}
        )

    v = verifier(handler)
    assert (await v.verify(token())).email_verified is False
    assert (await v.verify(token())).email_verified is True
    assert (await v.verify(token())).email_verified is True  # cached once confirmed


async def test_email_in_the_token_skips_the_lookup() -> None:
    v = verifier()
    claims = await v.verify(token(email="kofi@example.com"))
    assert claims.email == "kofi@example.com"
    assert v.calls == []  # type: ignore[attr-defined]


async def test_the_published_issuer_is_accepted_and_read_once() -> None:
    v = verifier()
    for _ in range(3):
        assert (await v.verify(token(email="a@b.co"))).email == "a@b.co"
    [read] = v.discovered  # type: ignore[attr-defined]
    assert str(read.url) == f"https://api.workos.com{DISCOVERY}"
    assert "authorization" not in read.headers  # a public document: no API key sent


@pytest.mark.parametrize(
    "issuer",
    [
        # Forms WorkOS has used, but not the one it publishes for this client: refused.
        "https://api.workos.com",
        "https://api.workos.com/",
        f"https://api.workos.com/user_management/{CLIENT_ID}",
        "https://api.workos.com/user_management/client_01M5JKNXDQ23KT03A9NX7VTFAW",
        "https://appreciative-beauty-51.authkit.app",
        ISSUER + "/",
        ISSUER.upper(),
        "https://evil.example",
        "https://x.authkit.app.evil.example",
        "https://api.workos.com/user_management/client_x/../evil",
    ],
)
async def test_any_other_issuer_is_refused(issuer: str) -> None:
    with pytest.raises(jwt.InvalidIssuerError):
        await verifier().verify(token(iss=issuer, email="a@b.co"))


@pytest.mark.parametrize(
    "aud",
    [CLIENT_ID, [CLIENT_ID], ["https://api.example", CLIENT_ID]],
)
async def test_an_audience_naming_this_client_is_accepted(aud: Any) -> None:
    assert (await verifier().verify(token(aud=aud, email="a@b.co"))).email == "a@b.co"


@pytest.mark.parametrize(
    "aud",
    ["client_someone_else", ["client_someone_else"], [], "", 7, {"aud": CLIENT_ID}],
)
async def test_an_audience_that_does_not_name_this_client_is_refused(aud: Any) -> None:
    with pytest.raises(jwt.InvalidAudienceError):
        await verifier().verify(token(aud=aud, email="a@b.co"))


@pytest.mark.parametrize(
    ("override", "key"),
    [
        ({"client_id": "client_someone_else"}, KEY),
        ({"client_id": None}, KEY),  # no claim: not ours to accept
        ({"iss": None}, KEY),
        ({"exp": int(time.time()) - 10}, KEY),
        ({}, OTHER_KEY),
    ],
)
async def test_rejects_bad_tokens(override: dict[str, Any], key: Any) -> None:
    with pytest.raises(jwt.PyJWTError):
        await verifier().verify(token(key, email="a@b.co", **override))


async def test_a_configured_issuer_is_compared_instead_of_the_published_one() -> None:
    """For an environment whose tokens use another issuer mode (WorkOS: discovery still
    publishes the default issuer then), ``CLOUDOPTICS_WORKOS_ISSUER`` names it."""
    custom = "https://auth.cloudoptics.example"
    v = verifier(expected_issuer=custom)
    assert (await v.verify(token(iss=custom, email="a@b.co"))).email == "a@b.co"
    with pytest.raises(jwt.InvalidIssuerError):
        await v.verify(token(email="a@b.co"))  # the published one, now not ours
    assert v.discovered == []  # type: ignore[attr-defined]
    settings = Settings(
        auth_mode="oidc", workos_client_id=CLIENT_ID, workos_issuer=custom, workos_api_key="k"
    )
    built = build_verifier(settings)
    assert isinstance(built, WorkOSVerifier) and built.expected_issuer == custom


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda _r: httpx.Response(404, json={}), id="404"),
        pytest.param(lambda _r: httpx.Response(500, json={}), id="500"),
        pytest.param(lambda _r: httpx.Response(200, json={"jwks_uri": "x"}), id="no-issuer"),
        pytest.param(lambda _r: discovery("http://api.workos.com"), id="not-https"),
        pytest.param(lambda _r: httpx.Response(200, text="<html>"), id="not-json"),
        pytest.param(lambda _r: httpx.Response(200, json=[ISSUER]), id="list"),
        pytest.param(lambda _r: httpx.Response(200, json=ISSUER), id="string"),
        pytest.param(lambda _r: httpx.Response(200, json=None), id="null"),
    ],
)
async def test_without_a_published_issuer_sign_in_fails_closed(answer: Any) -> None:
    with pytest.raises(ProviderError):
        await verifier(published=answer).verify(token(email="a@b.co"))


async def test_the_issuer_is_read_again_after_an_hour_and_the_last_one_stands_in() -> None:
    state = {"fail": False}

    def published(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            raise httpx.ConnectError("down", request=request)
        return discovery()

    v = verifier(published=published)
    assert (await v.verify(token(email="a@b.co"))).email == "a@b.co"
    read_at, issuer = v._issuer_known  # type: ignore[misc]
    v._issuer_known = (read_at - auth.ISSUER_TTL_SECONDS - 1, issuer)
    state["fail"] = True
    # WorkOS is down: the issuer it published last still decides, and is tried again later.
    assert (await v.verify(token(email="a@b.co"))).email == "a@b.co"
    assert (await v.verify(token(email="a@b.co"))).email == "a@b.co"
    assert len(v.discovered) == 2  # type: ignore[attr-defined]
    with pytest.raises(jwt.InvalidIssuerError):
        await v.verify(token(iss="https://api.workos.com", email="a@b.co"))


async def test_one_discovery_read_at_a_time() -> None:
    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return discovery()

    v = verifier(published=slow)
    claims = await asyncio.gather(*(v.verify(token(email="a@b.co")) for _ in range(10)))
    assert {c.email for c in claims} == {"a@b.co"}
    assert len(v.discovered) == 1  # type: ignore[attr-defined]


async def test_unknown_user_is_rejected() -> None:
    v = verifier(lambda _r: httpx.Response(404, json={"message": "not found"}))
    with pytest.raises(jwt.InvalidTokenError):
        await v.verify(token())


@pytest.mark.parametrize("body", [[], "user", None, {"id": "user_01ABC"}])
async def test_a_user_answer_without_an_email_is_a_provider_error(body: Any) -> None:
    v = verifier(lambda _r: httpx.Response(200, json=body))
    with pytest.raises(ProviderError):
        await v.verify(token())


async def refused_line(
    v: WorkOSVerifier, tok: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> str:
    """The one log line a refused bearer token writes."""
    monkeypatch.setattr(auth, "get_verifier", lambda: v)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {tok}".encode())]})
    caplog.set_level(logging.WARNING, logger="cloudoptics.identity.auth")
    with pytest.raises(HTTPException) as refused:
        await auth.bearer_claims(request)
    assert refused.value.status_code == 401
    [record] = caplog.records
    return record.getMessage()


async def test_a_refused_token_is_logged_on_one_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """PyJWT's refusal of an unknown key quotes the ``kid`` of the token's unverified header;
    the line escapes it, so a ``kid`` holding a new line cannot start a line of its own."""
    v = verifier()
    jwk = {**jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "kid": "k1"}
    v._jwks = jwt.PyJWKClient(f"https://api.workos.com/sso/jwks/{CLIENT_ID}")
    v._jwks.fetch_data = lambda: {"keys": [jwk]}  # type: ignore[method-assign]
    kid = "x\nsecond line\r"
    tok = jwt.encode({"sub": "user_01ABC"}, KEY, algorithm="RS256", headers={"kid": kid})
    message = await refused_line(v, tok, monkeypatch, caplog)
    assert "\n" not in message and "\r" not in message
    assert message == (
        "rejected bearer token: PyJWKClientError "
        "'Unable to find a signing key that matches: \"x\\nsecond line\\r\"'"
    )


async def test_an_issuer_refusal_stays_readable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The line names the issuer the token carried, for setting ``CLOUDOPTICS_WORKOS_ISSUER``."""
    other = "https://auth.example.com"
    message = await refused_line(verifier(), token(iss=other), monkeypatch, caplog)
    assert message == (
        "rejected bearer token: InvalidIssuerError "
        f"\"issuer '{other}' is not the one expected for this client\""
    )


@pytest.mark.parametrize("code", [401, 403, 500])
async def test_unusable_api_key_is_a_provider_error_not_a_bad_token(code: int) -> None:
    v = verifier(lambda _r: httpx.Response(code, json={"message": "no"}))
    with pytest.raises(ProviderError):
        await v.verify(token())


async def test_auth_config_reports_workos(client) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    settings.auth_mode, settings.workos_client_id = "oidc", CLIENT_ID
    try:
        body = (await client.get("/v1/auth/config")).json()
    finally:
        settings.auth_mode, settings.workos_client_id = "dev", ""
    assert body == {
        "mode": "oidc",
        "configured": True,
        "provider": "workos",
        "issuer": None,
        "clientId": CLIENT_ID,
    }
