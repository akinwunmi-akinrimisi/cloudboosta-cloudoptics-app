import uuid

import pytest
from httpx import AsyncClient


async def create_tenant(client: AsyncClient, headers: dict[str, str], **body: object) -> dict:
    payload = {"name": "Acme Pay", "countryCode": "NG", **body}
    r = await client.post("/v1/tenants", json=payload, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def test_requires_a_bearer_token(client: AsyncClient) -> None:
    r = await client.get("/v1/me")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.headers["content-type"].startswith("application/problem+json")


async def test_rejects_a_forged_token(client: AsyncClient) -> None:
    r = await client.get("/v1/me", headers={"Authorization": "Bearer not.a.jwt"})
    assert r.status_code == 401


async def test_first_request_provisions_the_user(client: AsyncClient, login) -> None:
    # An address of its own: another test signs in as ada@example.com and makes workspaces.
    email = f"ada-{uuid.uuid4().hex[:6]}@example.com"
    headers = await login(email)
    r = await client.get("/v1/me", headers=headers)
    assert r.status_code == 200
    me = r.json()
    assert me["email"] == email
    assert me["currency"] == "USD"
    assert me["memberships"] == []


async def test_create_workspace_uses_country_defaults(client: AsyncClient, login) -> None:
    headers = await login()
    tenant = await create_tenant(client, headers, name="  Lagos Ledger  ")
    assert tenant["name"] == "Lagos Ledger"
    assert tenant["paidInCurrency"] == "NGN"
    assert tenant["timeZone"] == "Africa/Lagos"
    assert tenant["role"] == "admin"

    kenya = await create_tenant(client, headers, name="Nairobi", countryCode="KE")
    # Bills are paid in USD outside Nigeria unless the admin says otherwise (PRD v2 FXT AC1).
    assert (kenya["paidInCurrency"], kenya["timeZone"]) == ("USD", "Africa/Nairobi")

    me = (await client.get("/v1/me", headers=headers)).json()
    assert {m["tenantName"] for m in me["memberships"]} == {"Lagos Ledger", "Nairobi"}


async def test_validation_errors_are_problem_json(client: AsyncClient, login) -> None:
    headers = await login()
    r = await client.post(
        "/v1/tenants",
        json={"name": "X", "countryCode": "ng", "timeZone": "Mars/Base"},
        headers=headers,
    )
    assert r.status_code == 422
    fields = {e["field"] for e in r.json()["errors"]}
    assert {"countryCode", "timeZone"} <= fields


async def test_other_users_cannot_see_a_workspace(client: AsyncClient, login) -> None:
    owner = await login()
    tenant = await create_tenant(client, owner)
    stranger = await login()
    for path in ("", "/members", "/audit-log"):
        r = await client.get(f"/v1/tenants/{tenant['id']}{path}", headers=stranger)
        assert r.status_code == 404, path
    r = await client.get(f"/v1/tenants/{uuid.uuid4()}", headers=stranger)
    assert r.status_code == 404


async def test_roles_are_enforced(client: AsyncClient, login, owner_sql) -> None:
    admin = await login()
    tenant = await create_tenant(client, admin)
    viewer_email = "viewer@example.com"
    viewer = await login(viewer_email)
    await client.get("/v1/me", headers=viewer)  # provisions the user
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) "
        "SELECT %s, id, 'viewer' FROM app_user WHERE email = %s",
        tenant["id"],
        viewer_email,
    )
    r = await client.get(f"/v1/tenants/{tenant['id']}", headers=viewer)
    assert r.status_code == 200 and r.json()["role"] == "viewer"
    r = await client.patch(f"/v1/tenants/{tenant['id']}", json={"name": "x"}, headers=viewer)
    assert r.status_code == 403
    r = await client.get(f"/v1/tenants/{tenant['id']}/audit-log", headers=viewer)
    assert r.status_code == 403
    members = (await client.get(f"/v1/tenants/{tenant['id']}/members", headers=viewer)).json()
    assert sorted(m["role"] for m in members) == ["admin", "viewer"]


async def test_admin_update_is_audited(client: AsyncClient, login) -> None:
    headers = await login(mfa=True)  # requiring MFA needs an MFA session
    tenant = await create_tenant(client, headers)
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}",
        json={"paidInCurrency": "USD", "mfaRequired": True},
        headers=headers,
    )
    assert r.status_code == 200
    assert r.json()["paidInCurrency"] == "USD" and r.json()["mfaRequired"] is True
    log = (await client.get(f"/v1/tenants/{tenant['id']}/audit-log", headers=headers)).json()[
        "entries"
    ]
    assert [e["action"] for e in log] == ["tenant.updated", "tenant.created"]
    assert log[0]["before"] == {"paid_in_currency": "NGN", "mfa_required": False}


async def test_patch_me_currency(client: AsyncClient, login) -> None:
    headers = await login()
    r = await client.patch("/v1/me", json={"currency": "NGN"}, headers=headers)
    assert r.status_code == 200 and r.json()["currency"] == "NGN"
    r = await client.patch("/v1/me", json={"currency": "EUR"}, headers=headers)
    assert r.status_code == 422


@pytest.mark.parametrize("env", ["staging", "production"])
def test_dev_auth_is_refused_outside_dev(env: str) -> None:
    from cloudoptics.platform.settings import Settings

    with pytest.raises(ValueError, match="auth_mode=dev"):
        Settings(environment=env, auth_mode="dev")
    with pytest.raises(ValueError, match="jobs_mode"):
        Settings(environment=env, auth_mode="oidc")
    with pytest.raises(ValueError, match="data key"):
        Settings(environment=env, auth_mode="oidc", jobs_mode="queue")


def test_digitalocean_style_database_urls_get_the_psycopg_driver() -> None:
    from cloudoptics.platform.settings import Settings

    s = Settings(
        database_url="postgresql://doadmin:x@db.example:25060/cloudoptics?sslmode=require",
        app_database_url="postgres://cloudoptics_app:y@db.example:25060/cloudoptics",
    )
    assert s.database_url.startswith("postgresql+psycopg://doadmin:")
    assert s.database_url.endswith("?sslmode=require")
    assert s.app_database_url.startswith("postgresql+psycopg://cloudoptics_app:")


async def test_oidc_without_configuration_is_a_clear_503(client: AsyncClient) -> None:
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    settings.auth_mode = "oidc"
    try:
        r = await client.get("/v1/me", headers={"Authorization": "Bearer x.y.z"})
    finally:
        settings.auth_mode = "dev"
    assert r.status_code == 503
    assert r.json()["title"] == "Sign-in is not configured yet"


async def test_auth_config_tells_the_web_app_which_sign_in_to_show(client: AsyncClient) -> None:
    from cloudoptics.platform.settings import get_settings

    assert (await client.get("/v1/auth/config")).json() == {
        "mode": "dev",
        "configured": True,
        "provider": None,
        "issuer": None,
        "clientId": None,
    }
    settings = get_settings()
    settings.auth_mode = "oidc"
    try:
        body = (await client.get("/v1/auth/config")).json()
    finally:
        settings.auth_mode = "dev"
    assert body["mode"] == "oidc" and body["configured"] is False


class FixedClaims:
    """A verifier like WorkOS's, where each token names an identity set by the test."""

    def __init__(self) -> None:
        from cloudoptics.identity.auth import Claims

        self.claims: dict[str, Claims] = {}
        self.make = Claims

    def add(self, token: str, email: str, verified: bool) -> dict[str, str]:
        self.claims[token] = self.make(
            subject=f"workos|{token}", email=email, name=None, email_verified=verified
        )
        return {"Authorization": f"Bearer {token}"}

    async def verify(self, token: str):  # type: ignore[no-untyped-def]
        return self.claims[token]

    async def mfa_enrolled(self, subject: str) -> bool:
        return False


@pytest.fixture
def identities(monkeypatch) -> FixedClaims:  # type: ignore[no-untyped-def]
    from cloudoptics.identity import auth, deps

    fake = FixedClaims()
    monkeypatch.setattr(auth, "get_verifier", lambda: fake)
    monkeypatch.setattr(deps, "get_verifier", lambda: fake)
    return fake


async def test_a_verified_identity_takes_an_email_over_from_an_unverified_one(
    client: AsyncClient, identities: FixedClaims, owner_sql
) -> None:
    """Audit run 1, lead 17: the email is unique, so a second subject presenting it got a
    500 on every request. The policy (identity/deps.py) is deterministic instead."""
    email = f"shared-{uuid.uuid4().hex[:8]}@example.com"
    first = identities.add(f"a{uuid.uuid4().hex[:8]}", email, verified=False)
    me = await client.get("/v1/me", headers=first)
    assert me.status_code == 200
    first_id = me.json()["id"]
    tenant = await create_tenant(client, first)

    second = identities.add(f"b{uuid.uuid4().hex[:8]}", email, verified=True)
    me = await client.get("/v1/me", headers=second)
    assert me.status_code == 200, me.text
    assert me.json()["email"] == email
    assert me.json()["id"] != first_id  # not merged: a new user, with no memberships
    assert me.json()["memberships"] == []
    # The first identity keeps its row and workspace under a placeholder address.
    [(held, verified)] = owner_sql(
        "SELECT email::text, email_verified FROM app_user WHERE id = %s", first_id
    )
    assert held == f"released+{first_id}@email-released.invalid"
    assert verified is False
    assert owner_sql(
        "SELECT count(*) FROM membership WHERE user_id = %s AND tenant_id = %s",
        first_id,
        tenant["id"],
    ) == [(1,)]

    # When the first identity signs in again, the verified holder keeps the email.
    again = await client.get("/v1/me", headers=first)
    assert again.status_code == 409
    assert again.json()["code"] == "email_in_use"
    assert again.headers["content-type"].startswith("application/problem+json")


@pytest.mark.parametrize(("holder_verified", "new_verified"), [(True, True), (True, False),
                                                                (False, False)])  # fmt: skip
async def test_other_email_collisions_are_a_clear_409(
    client: AsyncClient,
    identities: FixedClaims,
    owner_sql,
    holder_verified: bool,
    new_verified: bool,
) -> None:
    email = f"taken-{uuid.uuid4().hex[:8]}@example.com"
    holder = identities.add(f"h{uuid.uuid4().hex[:8]}", email, verified=holder_verified)
    holder_id = (await client.get("/v1/me", headers=holder)).json()["id"]
    newcomer = identities.add(f"n{uuid.uuid4().hex[:8]}", email, verified=new_verified)
    r = await client.get("/v1/me", headers=newcomer)
    assert r.status_code == 409
    assert r.json()["code"] == "email_in_use"
    assert owner_sql("SELECT email::text FROM app_user WHERE id = %s", holder_id) == [(email,)]
    assert owner_sql("SELECT count(*) FROM app_user WHERE email = %s", email) == [(1,)]
    # The holder is unaffected.
    assert (await client.get("/v1/me", headers=holder)).status_code == 200


async def test_tenant_says_whether_deployment_advice_is_on(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, monkeypatch
) -> None:
    """The web gates every S5b screen on `deployAdvice` (PR 10a review I3): the flag is on AND
    the workspace is listed, the same test the connectors route makes. Every other state is
    false, on create, get and patch."""
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    headers = await login("ada@example.com")
    created = await create_tenant(client, headers)
    tenant = created["id"]
    other = str(uuid.uuid4())

    async def seen() -> list[bool]:
        got = await client.get(f"/v1/tenants/{tenant}", headers=headers)
        patched = await client.patch(f"/v1/tenants/{tenant}", json={}, headers=headers)
        assert got.status_code == patched.status_code == 200
        return [got.json()["deployAdvice"], patched.json()["deployAdvice"]]

    # Default: flag off, nobody listed.
    assert created["deployAdvice"] is False
    assert await seen() == [False, False]
    # Listed but the flag is off.
    monkeypatch.setattr(settings, "costmap_deploy_workspaces", f"{other}, {tenant}")
    assert await seen() == [False, False]
    # Flag on, but this workspace is not listed.
    monkeypatch.setattr(settings, "costmap_deploy_workspaces", other)
    monkeypatch.setattr(settings, "costmap_deploy", True)
    assert await seen() == [False, False]
    # Flag on and listed.
    monkeypatch.setattr(settings, "costmap_deploy_workspaces", f"{other}, {tenant}")
    assert await seen() == [True, True]
    # Another workspace of the same user is not switched on by it.
    second = await create_tenant(client, headers, name="Second")
    assert second["deployAdvice"] is False
