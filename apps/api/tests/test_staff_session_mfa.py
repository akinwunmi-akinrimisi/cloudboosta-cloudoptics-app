"""Staff sessions must have used MFA (OWASP ASVS 4.0.3, 4.3.1; identity/auth.py
``session_used_mfa``).

WorkOS access tokens carry no ``amr`` claim, and an enrolled factor does not prove that a
given session completed TOTP (WorkOS AuthKit MFA docs). So for staff the API reads the token's
session (``sid``) from the WorkOS sessions API and admits it only when it is active, was not
created by impersonation, began by a method AuthKit asks an enrolled user's TOTP code for
(password, email code, social OAuth), and began after the user's authenticator was enrolled.
Everything else, SSO included, is refused, and a lookup that fails is 503: never access
without the check. A fake WorkOS answers here, through httpx's mock transport.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from test_staff_mfa_before_connection import StaffWorkOS, bearer, every_connection_free, staff  # noqa: F401 - pytest fixture
from test_support_access import grant, workspace
from test_workos_auth import token as workos_token
from test_workos_auth import verifier as workos_verifier

from cloudoptics.identity import auth
from cloudoptics.identity.auth import ProviderCredentialError, ProviderError

USER = "workos|user_01ABC"
SID = "session_01"
FACTOR = {"id": "auth_factor_1", "type": "totp", "created_at": "2026-12-01T09:00:00.000Z"}
APP_IN_TRANSACTION = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = 'cloudoptics_app' AND xact_start IS NOT NULL"
)


def session(**fields: Any) -> dict[str, Any]:
    """A WorkOS session object (API reference, Session), password sign-in by default."""
    return {
        "object": "session",
        "id": SID,
        "user_id": "user_01ABC",
        "status": "active",
        "auth_method": "password",
        "expires_at": "2026-12-27T09:00:00.000Z",
        "ended_at": None,
        "created_at": "2026-12-26T09:00:00.000Z",
        "updated_at": "2026-12-26T09:00:00.000Z",
        **fields,
    }


class FakeSessions:
    """WorkOS's sessions and auth factor lists for one user; records every call."""

    def __init__(self, sessions: list[dict[str, Any]], factors: list[dict[str, Any]]) -> None:
        self.sessions = sessions
        self.factors = factors
        self.calls: list[httpx.Request] = []
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "no"})
        _, _, _, user, what = request.url.path.split("/")
        if what not in ("sessions", "auth_factors"):
            return httpx.Response(404, json={"message": "not found"})
        mine = user == "user_01ABC"  # another user has no sessions or factors here
        data = (self.sessions if what == "sessions" else self.factors) if mine else []
        return httpx.Response(200, json={"object": "list", "data": data, "list_metadata": {}})


def checker(sessions: list[dict[str, Any]], factors: list[dict[str, Any]] | None = None) -> Any:
    fake = FakeSessions(sessions, [FACTOR] if factors is None else factors)
    v = workos_verifier(fake)
    v.fake = fake
    return v


async def test_a_password_session_after_enrolment_used_mfa() -> None:
    v = checker([session(id="session_newer"), session()])
    assert await v.session_used_mfa(USER, SID) is True
    sessions, factors = v.fake.calls
    assert sessions.url.path == "/user_management/users/user_01ABC/sessions"
    assert sessions.url.params["limit"] == "100"
    assert factors.url.path == "/user_management/users/user_01ABC/auth_factors"
    assert (factors.url.params["order"], factors.url.params["limit"]) == ("asc", "1")
    assert all(c.headers["authorization"] == "Bearer sk_test_key" for c in v.fake.calls)


@pytest.mark.parametrize("method", ["password", "magic_code", "oauth"])
async def test_methods_authkit_asks_the_code_for_are_accepted(method: str) -> None:
    assert await checker([session(auth_method=method)]).session_used_mfa(USER, SID) is True


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"auth_method": "sso"}, id="sso"),
        pytest.param({"auth_method": "impersonation"}, id="impersonation-method"),
        pytest.param({"impersonator": {"email": "a@b.co", "reason": "x"}}, id="impersonator"),
        pytest.param({"auth_method": "passkey"}, id="passkey"),
        pytest.param({"auth_method": "external_auth"}, id="external"),
        pytest.param({"auth_method": "cross_app_auth"}, id="cross-app"),
        pytest.param({"auth_method": "migrated_session"}, id="migrated"),
        pytest.param({"auth_method": "unknown"}, id="unknown"),
        pytest.param({"auth_method": None}, id="no-method"),
        pytest.param({"status": "revoked"}, id="revoked"),
        pytest.param({"status": "expired"}, id="expired"),
        pytest.param({"id": "session_other"}, id="not-this-session"),
        # The authenticator was enrolled after this session began: it was never asked for.
        pytest.param({"created_at": "2026-11-30T09:00:00.000Z"}, id="before-enrolment"),
    ],
)
async def test_other_sessions_are_refused(fields: dict[str, Any]) -> None:
    assert await checker([session(**fields)]).session_used_mfa(USER, SID) is False


async def test_no_authenticator_is_refused() -> None:
    assert await checker([session()], factors=[]).session_used_mfa(USER, SID) is False


async def test_a_token_without_a_session_id_is_refused_without_asking() -> None:
    v = checker([session()])
    assert await v.session_used_mfa(USER, None) is False
    assert await v.session_used_mfa(USER, "") is False
    assert v.fake.calls == []


async def test_a_confirmed_session_is_reused_for_a_minute_a_refusal_never() -> None:
    v = checker([session()])
    assert await v.session_used_mfa(USER, SID) is True
    assert await v.session_used_mfa(USER, SID) is True
    assert len(v.fake.calls) == 2  # one sessions read and one factor read, then cached
    # Past its time the session is read again.
    v._staff_sessions[("user_01ABC", SID)] -= auth.SESSION_TTL_SECONDS + 1
    assert await v.session_used_mfa(USER, SID) is True
    assert len(v.fake.calls) == 4

    refused = checker([session(auth_method="sso")])
    assert await refused.session_used_mfa(USER, SID) is False
    assert await refused.session_used_mfa(USER, SID) is False
    assert len(refused.fake.calls) == 2  # an sso session needs no factor read, and is re-read


async def test_the_cache_is_per_user_and_session() -> None:
    v = checker([session()])
    assert await v.session_used_mfa(USER, SID) is True
    assert await v.session_used_mfa(USER, "session_02") is False  # another session: asked
    assert await v.session_used_mfa("workos|user_02XYZ", SID) is False  # another user: asked
    assert len(v.fake.calls) == 4  # 2 for the first; neither other one has the session: 1 each


async def test_one_session_lookup_at_a_time() -> None:
    calls: list[str] = []
    fake = FakeSessions([session()], [FACTOR])

    async def slow(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        await asyncio.sleep(0.1)
        return fake(request)

    v = workos_verifier(slow)
    answers = await asyncio.gather(*(v.session_used_mfa(USER, SID) for _ in range(10)))
    assert answers == [True] * 10
    assert len(calls) == 2
    assert v._session_lookups == {}


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, ProviderCredentialError), (403, ProviderCredentialError), (500, ProviderError)],
)
async def test_workos_errors_fail_closed(
    status: int, error: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    v = checker([session()])
    v.fake.status = status
    with pytest.raises(error):
        await v.session_used_mfa(USER, SID)
    assert "sk_test_key" not in caplog.text
    v.fake.status = 200
    assert await v.session_used_mfa(USER, SID) is True  # nothing failed was cached


async def test_a_network_error_or_a_malformed_answer_is_a_provider_error() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderError):
        await workos_verifier(refused).session_used_mfa(USER, SID)
    with pytest.raises(ProviderError):
        await checker([session(created_at="not a time")]).session_used_mfa(USER, SID)
    for body in ({"data": "x"}, {"data": ["x"]}, [], "x", None):
        garbled = workos_verifier(lambda _r, body=body: httpx.Response(200, json=body))
        with pytest.raises(ProviderError):
            await garbled.session_used_mfa(USER, SID)


@pytest.mark.timing
async def test_a_slow_session_lookup_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "SESSION_LOOKUP_TIMEOUT_S", 0.2)

    async def hang(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"data": []})

    started = asyncio.get_running_loop().time()
    with pytest.raises(ProviderError):
        await workos_verifier(hang).session_used_mfa(USER, SID)
    assert asyncio.get_running_loop().time() - started < 2


async def test_the_token_session_id_reaches_the_claims() -> None:
    v = workos_verifier()
    assert (await v.verify(workos_token(email="a@b.co"))).session_id == "session_01"
    assert (await v.verify(workos_token(email="a@b.co", sid=None))).session_id is None


async def test_tokens_that_say_so_need_no_lookup() -> None:
    """Dev and OIDC tokens answer from ``amr``; their verifiers never call out."""
    from cloudoptics.identity.auth import DevVerifier

    assert await DevVerifier("s" * 32).session_used_mfa(USER, SID) is False


# --- through the API ------------------------------------------------------------------------

Sql = Callable[..., list[tuple[Any, ...]]]


@pytest.mark.parametrize(
    ("used", "status"),
    [(True, 201), (False, 401), (ProviderError("WorkOS session lookup returned 500"), 503)],
)
async def test_staff_routes_ask_about_this_session(
    client: AsyncClient,
    owner_sql: Sql,
    staff,  # type: ignore[no-untyped-def]  # noqa: F811
    used: bool | Exception,
    status: int,
) -> None:
    fake: StaffWorkOS = staff(used)
    fake.enrolled = True  # an enrolled factor alone admits no one
    day = f"2026-03-{(uuid.uuid4().int % 27) + 1:02d}"
    rate = {"currency": "SCR", "rate": "18.1", "rateDate": day, "reason": "test", "confirm": True}
    headers = bearer()
    r = await client.post("/v1/admin/fx/rates", json=rate, headers=headers)
    assert r.status_code == status, r.text
    if status == 401:
        assert r.json()["code"] == "mfa_required"
    token = headers["Authorization"].removeprefix("Bearer ")
    assert fake.sessions_asked == [(f"workos|{token}", f"sid-{token}")]
    stored = owner_sql(
        "SELECT count(*) FROM fx_rate WHERE currency = 'SCR' AND rate_date = %s", day
    )[0][0]
    assert stored == (1 if status == 201 else 0)


@pytest.mark.parametrize(("used", "status"), [(True, 200), (False, 401)])
async def test_break_glass_reads_ask_about_this_session_with_no_connection_held(
    client: AsyncClient,
    login,  # type: ignore[no-untyped-def]
    owner_sql: Sql,
    monkeypatch: pytest.MonkeyPatch,
    used: bool,
    status: int,
) -> None:
    """Reading a workspace under a grant checks the staff session too, and gives the
    request's connection back while WorkOS answers (ADR-029 §8)."""
    from cloudoptics.identity import deps
    from cloudoptics.platform import db
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    before = settings.platform_admin_emails
    email = f"staff-{uuid.uuid4().hex[:8]}@cloudoptics.example"
    settings.platform_admin_emails = email
    try:
        tenant, _admin, _ = await workspace(client, login)
        await grant(client, await login(email, mfa=True), tenant)
        # The same staff member, now through WorkOS: the token cannot say.
        fake = StaffWorkOS(email, used, stop=True)
        monkeypatch.setattr(auth, "get_verifier", lambda: fake)
        monkeypatch.setattr(deps, "get_verifier", lambda: fake)
        token = f"staffer{uuid.uuid4().hex[:8]}"
        subject = f"workos|{token}"
        owner_sql("UPDATE app_user SET auth_subject = %s WHERE email = %s", subject, email)
        request = asyncio.create_task(
            client.get(f"/v1/tenants/{tenant}", headers={"Authorization": f"Bearer {token}"})
        )
        try:
            await asyncio.wait_for(fake.entered.wait(), 15)
            engine = db.get_engine()
            seen = {
                "checked_out": engine.pool.checkedout(),
                "app_transactions": int(owner_sql(APP_IN_TRANSACTION)[0][0]),
                "every_connection_free": await every_connection_free(engine),
            }
        finally:
            fake.go.set()
        r = await request
    finally:
        settings.platform_admin_emails = before
    assert seen == {"checked_out": 0, "app_transactions": 0, "every_connection_free": True}
    assert r.status_code == status, r.text
    assert fake.sessions_asked == [(f"workos|{token}", f"sid-{token}")]
    assert fake.enrolled_asked == []  # an enrolled factor alone admits no one
