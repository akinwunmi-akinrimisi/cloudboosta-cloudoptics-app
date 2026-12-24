"""Accepting the terms at sign-up (ADR-027; PRD 3a legal pages). Off by default."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from httpx import AsyncClient

from cloudoptics.platform.settings import Settings, get_settings

Sql = Callable[..., list[tuple[object, ...]]]


@pytest.fixture
def terms() -> Iterator[Settings]:
    settings = get_settings()
    saved = settings.model_dump()
    settings.terms_acceptance_required = True
    settings.terms_version = "2027-01-01"
    yield settings
    for k, v in saved.items():
        setattr(settings, k, v)


async def test_3a_4_off_by_default(client: AsyncClient, login) -> None:  # type: ignore[no-untyped-def]
    assert Settings().terms_acceptance_required is False
    headers = await login()
    me = (await client.get("/v1/me", headers=headers)).json()
    assert me["termsToAccept"] is None
    r = await client.post(
        "/v1/tenants", json={"name": "No Terms Ltd", "countryCode": "NG"}, headers=headers
    )
    assert r.status_code == 201


async def test_3a_4_a_person_accepts_the_terms_before_using_the_app(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, terms: Settings
) -> None:
    headers = await login()
    me = (await client.get("/v1/me", headers=headers)).json()
    assert me["termsToAccept"] == "2027-01-01"

    blocked = await client.post(
        "/v1/tenants", json={"name": "Too Soon Ltd", "countryCode": "NG"}, headers=headers
    )
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "terms_not_accepted"
    assert owner_sql("SELECT 1 FROM tenant WHERE name = 'Too Soon Ltd'") == []
    for path in (f"/v1/tenants/{me['id']}", f"/v1/tenants/{me['id']}/members"):
        r = await client.get(path, headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "terms_not_accepted", path

    stale = await client.post("/v1/me/terms", json={"version": "2026-06-01"}, headers=headers)
    assert stale.status_code == 409 and stale.json()["code"] == "terms_version_changed"
    assert owner_sql("SELECT terms_version FROM app_user WHERE id = %s", me["id"]) == [(None,)]

    r = await client.post("/v1/me/terms", json={"version": "2027-01-01"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["termsToAccept"] is None
    [(version, age)] = owner_sql(
        "SELECT terms_version, now() - terms_accepted_at FROM app_user WHERE id = %s", me["id"]
    )
    assert version == "2027-01-01" and age.total_seconds() < 300  # type: ignore[attr-defined]
    [entry] = owner_sql(
        "SELECT actor_id::text, after FROM audit_log WHERE tenant_id IS NULL "
        "AND action = 'terms.accepted' AND target_id = %s",
        me["id"],
    )
    assert entry == (me["id"], {"version": "2027-01-01"})

    ok = await client.post(
        "/v1/tenants", json={"name": "After Terms Ltd", "countryCode": "NG"}, headers=headers
    )
    assert ok.status_code == 201, ok.text

    # New terms: asked again, and the old acceptance no longer lets the person through.
    terms.terms_version = "2027-06-01"
    assert (await client.get("/v1/me", headers=headers)).json()["termsToAccept"] == "2027-06-01"
    r = await client.get(f"/v1/tenants/{ok.json()['id']}", headers=headers)
    assert r.status_code == 403


async def test_3a_4_invitations_wait_for_the_terms(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, terms: Settings
) -> None:
    terms.terms_acceptance_required = False
    admin = await login()
    tenant = (
        await client.post(
            "/v1/tenants", json={"name": "Invite Co", "countryCode": "NG"}, headers=admin
        )
    ).json()["id"]
    guest = f"guest-{secrets.token_hex(3)}@example.com"
    r = await client.post(
        f"/v1/tenants/{tenant}/invites", json={"email": guest, "role": "viewer"}, headers=admin
    )
    assert r.status_code in (200, 201), r.text
    terms.terms_acceptance_required = True

    headers = await login(guest)
    me = (await client.get("/v1/me", headers=headers)).json()
    assert me["memberships"] == []
    await client.post("/v1/me/terms", json={"version": "2027-01-01"}, headers=headers)
    me = (await client.get("/v1/me", headers=headers)).json()
    assert [m["tenantId"] for m in me["memberships"]] == [tenant]


async def test_3a_4_deleting_the_account_needs_no_acceptance(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, terms: Settings
) -> None:
    email = f"leaver-{secrets.token_hex(3)}@example.com"
    headers = await login(email)
    r = await client.request("DELETE", "/v1/me", json={"confirmEmail": email}, headers=headers)
    assert r.status_code == 204, r.text


def test_3a_4_required_terms_need_a_version() -> None:
    with pytest.raises(ValueError, match="terms"):
        Settings(terms_acceptance_required=True, terms_version="")
    settings: Any = Settings(terms_acceptance_required=True, terms_version="2027-01-01")
    assert settings.terms_version == "2027-01-01"
