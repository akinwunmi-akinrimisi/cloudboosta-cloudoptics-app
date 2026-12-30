"""Tenant MFA policy (docs/06 FR-SEC-05, docs/10 T5): 401 mfa_required for sessions without MFA."""

import asyncio
import time
import uuid
from typing import Any

import httpx
import jwt
import pytest
from httpx import AsyncClient
from test_identity import create_tenant
from test_workos_auth import token as workos_token
from test_workos_auth import verifier as workos_verifier

from cloudoptics.identity import auth as auth_module
from cloudoptics.identity.auth import (
    Claims,
    DevVerifier,
    OidcVerifier,
    ProviderError,
    WorkOSVerifier,
    amr_has_mfa,
)


async def add_member(client: AsyncClient, login, owner_sql, tenant_id: str, role: str) -> str:
    email = f"{role}-{uuid.uuid4().hex[:6]}@example.com"
    await client.get("/v1/me", headers=await login(email))  # provisions the user
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) "
        "SELECT %s, id, %s FROM app_user WHERE email = %s",
        tenant_id,
        role,
        email,
    )
    return email


def tenant_paths(tenant_id: str) -> list[tuple[str, str]]:
    return [
        ("GET", f"/v1/tenants/{tenant_id}"),  # viewer
        ("GET", f"/v1/tenants/{tenant_id}/members"),  # viewer
        ("DELETE", f"/v1/tenants/{tenant_id}/budgets/{uuid.uuid4()}"),  # member
    ]


async def test_policy_off_lets_sessions_without_mfa_in(client: AsyncClient, login) -> None:
    headers = await login()
    tenant = await create_tenant(client, headers)
    assert tenant["mfaRequired"] is False
    for method, path in tenant_paths(tenant["id"]):
        r = await client.request(method, path, headers=headers)
        assert r.status_code in (200, 404), (path, r.text)
        assert r.status_code != 401


async def test_admin_without_mfa_cannot_turn_the_policy_on(client: AsyncClient, login) -> None:
    headers = await login()
    tenant = await create_tenant(client, headers)
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}", json={"mfaRequired": True}, headers=headers
    )
    assert r.status_code == 409
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["code"] == "mfa_not_enabled"
    assert "multi-factor" in r.json()["title"]
    r = await client.get(f"/v1/tenants/{tenant['id']}", headers=headers)
    assert r.status_code == 200 and r.json()["mfaRequired"] is False
    # Turning it off, or other changes, stay allowed.
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}",
        json={"mfaRequired": False, "name": "Renamed"},
        headers=headers,
    )
    assert r.status_code == 200 and r.json()["name"] == "Renamed"


async def test_policy_on_blocks_sessions_without_mfa(client: AsyncClient, login, owner_sql) -> None:
    admin_email = f"admin-{uuid.uuid4().hex[:6]}@example.com"
    admin_mfa = await login(admin_email, mfa=True)
    tenant = await create_tenant(client, admin_mfa)
    member_email = await add_member(client, login, owner_sql, tenant["id"], "member")

    r = await client.patch(
        f"/v1/tenants/{tenant['id']}", json={"mfaRequired": True}, headers=admin_mfa
    )
    assert r.status_code == 200 and r.json()["mfaRequired"] is True

    for headers in (await login(member_email), await login(admin_email)):
        for method, path in tenant_paths(tenant["id"]):
            r = await client.request(method, path, headers=headers)
            assert r.status_code == 401, (path, r.text)
            body = r.json()
            assert body["code"] == "mfa_required"
            assert "multi-factor" in body["title"]
            assert r.headers["content-type"].startswith("application/problem+json")
            assert 'error="insufficient_user_authentication"' in r.headers["www-authenticate"]
        # The admin cannot undo the policy from a session without MFA either.
        r = await client.patch(
            f"/v1/tenants/{tenant['id']}", json={"mfaRequired": False}, headers=headers
        )
        assert r.status_code == 401 and r.json()["code"] == "mfa_required"
        # /v1/me still answers, with the workspace list, so the app can explain.
        r = await client.get("/v1/me", headers=headers)
        assert r.status_code == 200
        assert [m["tenantId"] for m in r.json()["memberships"]] == [tenant["id"]]

    member_mfa = await login(member_email, mfa=True)
    for method, path in tenant_paths(tenant["id"]):
        r = await client.request(method, path, headers=member_mfa)
        assert r.status_code in (200, 404), (path, r.text)


async def test_strangers_still_get_404_not_mfa_required(client: AsyncClient, login) -> None:
    admin = await login(mfa=True)
    tenant = await create_tenant(client, admin)
    await client.patch(f"/v1/tenants/{tenant['id']}", json={"mfaRequired": True}, headers=admin)
    r = await client.get(f"/v1/tenants/{tenant['id']}", headers=await login())
    assert r.status_code == 404


async def test_turning_the_policy_off_lets_everyone_back(
    client: AsyncClient, login, owner_sql
) -> None:
    admin = await login(mfa=True)
    tenant = await create_tenant(client, admin)
    viewer_email = await add_member(client, login, owner_sql, tenant["id"], "viewer")
    path = f"/v1/tenants/{tenant['id']}"
    await client.patch(path, json={"mfaRequired": True}, headers=admin)
    assert (await client.get(path, headers=await login(viewer_email))).status_code == 401
    r = await client.patch(path, json={"mfaRequired": False}, headers=admin)
    assert r.status_code == 200
    assert (await client.get(path, headers=await login(viewer_email))).status_code == 200


# --- Provider signals ---------------------------------------------------------------


class FakeWorkOS:
    """A verifier like WorkOS's: tokens cannot say, so mfa_enrolled is asked."""

    def __init__(self, enrolled: bool | Exception) -> None:
        self.enrolled = enrolled
        self.asked: list[str] = []

    async def verify(self, token: str) -> Claims:
        return Claims(subject=f"workos|{token}", email=f"{token}@example.com", name=None, mfa=None)

    async def mfa_enrolled(self, subject: str) -> bool:
        self.asked.append(subject)
        if isinstance(self.enrolled, Exception):
            raise self.enrolled
        return self.enrolled


@pytest.mark.parametrize(
    ("enrolled", "expected"),
    [(True, 200), (False, 401), (ProviderError("WorkOS down"), 503)],
)
async def test_workos_sessions_use_the_enrolled_factor(
    client: AsyncClient, login, owner_sql, monkeypatch, enrolled: Any, expected: int
) -> None:
    from cloudoptics.identity import auth, deps

    admin = await login(mfa=True)
    tenant = await create_tenant(client, admin)
    await client.patch(f"/v1/tenants/{tenant['id']}", json={"mfaRequired": True}, headers=admin)

    fake = FakeWorkOS(enrolled)
    monkeypatch.setattr(auth, "get_verifier", lambda: fake)
    monkeypatch.setattr(deps, "get_verifier", lambda: fake)
    user = f"user_{uuid.uuid4().hex[:8]}"
    headers = {"Authorization": f"Bearer {user}"}
    assert (await client.get("/v1/me", headers=headers)).status_code == 200
    assert fake.asked == []  # no lookup outside a tenant that requires MFA
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) "
        "SELECT %s, id, 'viewer' FROM app_user WHERE auth_subject = %s",
        tenant["id"],
        f"workos|{user}",
    )
    r = await client.get(f"/v1/tenants/{tenant['id']}", headers=headers)
    assert r.status_code == expected, r.text
    assert fake.asked == [f"workos|{user}"]


def test_amr_values() -> None:
    assert amr_has_mfa({"amr": ["pwd", "otp"]})
    assert amr_has_mfa({"amr": ["mfa"]})
    assert amr_has_mfa({"amr": ["hwk"]})
    assert not amr_has_mfa({"amr": ["pwd"]})
    assert not amr_has_mfa({"amr": "otp"})  # must be an array (RFC 8176)
    assert not amr_has_mfa({})


async def test_dev_tokens_carry_the_mfa_flag() -> None:
    v = DevVerifier("s" * 32)
    assert (await v.verify(v.mint("a@example.com"))).mfa is False
    assert (await v.verify(v.mint("a@example.com", mfa=True))).mfa is True


async def test_oidc_tokens_read_amr() -> None:
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    v = OidcVerifier("https://idp.example", "api", "https://idp.example/jwks")
    signing = jwt.PyJWK.from_dict(
        jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    )
    v._jwks.get_signing_key_from_jwt = lambda _t: signing  # type: ignore[method-assign]
    now = int(time.time())
    base = {"iss": "https://idp.example", "aud": "api", "sub": "u1", "email": "a@b.co"}
    for amr, expected in ((["pwd", "otp"], True), (["pwd"], False), (None, False)):
        claims = {**base, "exp": now + 60, **({"amr": amr} if amr else {})}
        assert (await v.verify(jwt.encode(claims, key, algorithm="RS256"))).mfa is expected


async def test_workos_token_without_amr_defers_to_the_factor_lookup() -> None:
    v = workos_verifier()
    assert (await v.verify(workos_token(email="a@b.co"))).mfa is None
    assert (await v.verify(workos_token(email="a@b.co", amr=["pwd", "otp"]))).mfa is True
    assert (await v.verify(workos_token(email="a@b.co", amr=["pwd"]))).mfa is False


@pytest.mark.parametrize(
    ("factors", "expected"), [([{"id": "auth_factor_1", "type": "totp"}], True), ([], False)]
)
async def test_workos_factor_lookup_is_cached(factors: list[Any], expected: bool) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": factors, "list_metadata": {}})

    v = workos_verifier(handler)
    assert await v.mfa_enrolled("workos|user_01ABC") is expected
    assert await v.mfa_enrolled("workos|user_01ABC") is expected
    assert len(calls) == 1
    assert calls[0].url.path == "/user_management/users/user_01ABC/auth_factors"
    assert calls[0].headers["authorization"] == "Bearer sk_test_key"


async def test_workos_factor_lookup_failure_is_a_provider_error() -> None:
    v = workos_verifier(lambda _r: httpx.Response(500, json={}))
    with pytest.raises(ProviderError):
        await v.mfa_enrolled("workos|user_01ABC")


# --- the WorkOS factor lookup is bounded (ADR-029 §8) -------------------------------------
# It runs while the request holds a database connection, so a slow WorkOS must not hold the
# pool: one lookup per user at a time, a time limit, the last known answer, else fail closed.

USER = "workos|user_01ABC"
TOTP = {"data": [{"id": "auth_factor_1", "type": "totp"}], "list_metadata": {}}


def _answer_is_old(v: Any, enrolled: bool, age: float) -> None:
    """The cached answer was read ``age`` seconds ago (so past its 60 s when age > 60)."""
    known_at = time.monotonic() - age
    v._factors["user_01ABC"] = (known_at + auth_module.FACTOR_TTL_SECONDS, enrolled)


async def test_3a_3_one_factor_lookup_per_user_at_a_time() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=TOTP)

    v = workos_verifier(handler)
    answers = await asyncio.gather(*(v.mfa_enrolled(USER) for _ in range(10)))
    assert answers == [True] * 10
    assert len(calls) == 1
    assert v._lookups == {}  # nothing left in flight


@pytest.mark.timing
async def test_3a_3_a_slow_factor_lookup_gives_up_and_fails_closed(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(auth_module, "FACTOR_LOOKUP_TIMEOUT_S", 0.2)

    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=TOTP)

    v = workos_verifier(slow)
    started = time.monotonic()
    with pytest.raises(ProviderError):
        await v.mfa_enrolled(USER)  # no answer known: closed
    assert time.monotonic() - started < 2


async def test_3a_3_a_network_error_is_a_provider_error_not_a_crash() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderError):
        await workos_verifier(refused).mfa_enrolled(USER)


@pytest.mark.parametrize("data", ["x", {"id": "auth_factor_01"}, ["x"], [], None, 1], ids=repr)
async def test_3a_3_any_other_shape_of_factor_list_is_no_factor(data: Any) -> None:
    """WorkOS documents ``data`` as a list of factor objects; anything else counts as no
    factor, so a workspace that requires MFA refuses."""
    v = workos_verifier(lambda _r: httpx.Response(200, json={"object": "list", "data": data}))
    assert await v.mfa_enrolled(USER) is False


@pytest.mark.parametrize("body", [[], "x", None])
async def test_3a_3_an_answer_that_is_not_an_object_is_a_provider_error(body: Any) -> None:
    v = workos_verifier(lambda _r: httpx.Response(200, json=body))
    with pytest.raises(ProviderError):
        await v.mfa_enrolled(USER)


def _failing_after_first(failure: str, first: dict[str, Any]) -> Any:
    """A WorkOS that answers ``first`` once, then fails the way ``failure`` says."""
    calls = {"n": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=first)
        if failure == "slow":
            await asyncio.sleep(5)
        if failure == "network":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(500, json={})

    handler.calls = calls  # type: ignore[attr-defined]
    return handler


FAILURES = ["server error", "slow", "network"]


# The first, in-process lookup must answer inside the 0.2 s FACTOR_LOOKUP_TIMEOUT_S the test
# sets, a wall-clock bound a slow runner could break (CI-SPEED).
@pytest.mark.timing
@pytest.mark.parametrize("failure", FAILURES)
async def test_3a_3_when_workos_fails_an_old_no_factor_answer_still_denies(
    monkeypatch, failure: str
) -> None:  # type: ignore[no-untyped-def]
    """A "no factor" answer can only deny, as a fresh check might: it stands in for up to
    FACTOR_STALE_SECONDS while WorkOS fails (ADR-029 §8)."""
    monkeypatch.setattr(auth_module, "FACTOR_LOOKUP_TIMEOUT_S", 0.2)
    handler = _failing_after_first(failure, {"data": []})
    v = workos_verifier(handler)
    assert await v.mfa_enrolled(USER) is False
    _answer_is_old(v, False, age=120)  # past its 60 s: WorkOS is asked again, and fails
    assert await v.mfa_enrolled(USER) is False
    assert handler.calls["n"] == 2
    _answer_is_old(v, False, age=auth_module.FACTOR_STALE_SECONDS + 10)
    with pytest.raises(ProviderError):
        await v.mfa_enrolled(USER)


# The first, in-process lookup must answer inside the 0.2 s FACTOR_LOOKUP_TIMEOUT_S the test
# sets, a wall-clock bound a slow runner could break (CI-SPEED).
@pytest.mark.timing
@pytest.mark.parametrize("failure", FAILURES)
async def test_3a_3_a_removed_factor_is_never_vouched_for_by_an_old_answer(
    monkeypatch, failure: str
) -> None:  # type: ignore[no-untyped-def]
    """A "has a factor" answer is trusted for its 60 s and no longer: past that, the factor
    may have been removed, so a WorkOS failure fails closed instead of letting the user in."""
    monkeypatch.setattr(auth_module, "FACTOR_LOOKUP_TIMEOUT_S", 0.2)
    handler = _failing_after_first(failure, TOTP)
    v = workos_verifier(handler)
    assert await v.mfa_enrolled(USER) is True
    _answer_is_old(v, True, age=auth_module.FACTOR_TTL_SECONDS - 30)
    assert await v.mfa_enrolled(USER) is True  # within its 60 s: WorkOS is not asked
    assert handler.calls["n"] == 1
    for age in (auth_module.FACTOR_TTL_SECONDS + 1, 120, 3000):
        _answer_is_old(v, True, age=age)
        with pytest.raises(ProviderError):
            await v.mfa_enrolled(USER)


@pytest.mark.parametrize("refused", [401, 403])
@pytest.mark.parametrize("known", [True, False, None])
async def test_3a_3_workos_refusing_our_key_fails_closed_and_logs_an_error(
    caplog, refused: int, known: bool | None
) -> None:  # type: ignore[no-untyped-def]
    """401/403 means our API key is wrong: nothing to wait out, so no cached answer stands
    in, whatever it says, and the error is logged (without the key)."""
    v = workos_verifier(lambda _r: httpx.Response(refused, json={"message": "Unauthorized"}))
    if known is not None:
        _answer_is_old(v, known, age=120)
    with (
        caplog.at_level("WARNING", logger="cloudoptics.identity.auth"),
        pytest.raises(ProviderError),
    ):
        await v.mfa_enrolled(USER)
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1, caplog.records
    assert str(refused) in errors[0].getMessage()
    assert "sk_test_key" not in caplog.text
    assert not [r for r in caplog.records if r.levelname == "WARNING"]  # no stand-in used


@pytest.mark.timing
async def test_3a_3_a_workspace_requiring_mfa_answers_503_quickly_when_workos_hangs(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """Through the API: with no known answer the request fails closed (503) after the
    lookup's limit, not after httpx's 10 s; an old "has a factor" answer is not reused (503),
    an old "no factor" answer denies (401 mfa_required)."""
    from cloudoptics.identity import auth, deps

    monkeypatch.setattr(auth_module, "FACTOR_LOOKUP_TIMEOUT_S", 0.3)
    hang = {"on": True}

    async def handler(_r: httpx.Request) -> httpx.Response:
        if hang["on"]:
            await asyncio.sleep(10)
        return httpx.Response(200, json=TOTP)

    class SlowWorkOS(WorkOSVerifier):
        async def verify(self, token: str) -> Claims:
            return Claims(
                subject=f"workos|{token}", email=f"{token}@example.com", name=None, mfa=None
            )

    workos = SlowWorkOS(
        "client_x", "sk_test_key", http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    admin = await login(mfa=True)
    tenant = await create_tenant(client, admin)
    await client.patch(f"/v1/tenants/{tenant['id']}", json={"mfaRequired": True}, headers=admin)
    monkeypatch.setattr(auth, "get_verifier", lambda: workos)
    monkeypatch.setattr(deps, "get_verifier", lambda: workos)
    user = f"user_{uuid.uuid4().hex[:8]}"
    headers = {"Authorization": f"Bearer {user}"}
    assert (await client.get("/v1/me", headers=headers)).status_code == 200
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) "
        "SELECT %s, id, 'viewer' FROM app_user WHERE auth_subject = %s",
        tenant["id"],
        f"workos|{user}",
    )
    path = f"/v1/tenants/{tenant['id']}"
    started = time.monotonic()
    r = await client.get(path, headers=headers)
    assert r.status_code == 503, r.text
    assert time.monotonic() - started < 3
    hang["on"] = False
    assert (await client.get(path, headers=headers)).status_code == 200  # now known
    hang["on"] = True
    # Past its 60 s, WorkOS hangs: "has a factor" is not reused (it may have been removed).
    workos._factors[user] = (time.monotonic() - 1, True)
    assert (await client.get(path, headers=headers)).status_code == 503
    # A "no factor" answer still stands in: it denies, as a fresh check might.
    workos._factors[user] = (time.monotonic() - 1, False)
    r = await client.get(path, headers=headers)
    assert r.status_code == 401 and r.json()["code"] == "mfa_required", r.text
