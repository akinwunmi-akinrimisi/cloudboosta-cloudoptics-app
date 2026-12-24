"""Regression tests from the independent review of PR #200 (ADR-027).

Each reviewer proof of concept is kept here, turned round: it now shows the attack failing.
PoC 4 (the provider deleted, then the local erasure rolled back) is in
test_account_deletion.py (``..._a_failure_after_the_erasure_leaves_everything...``).
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastapi.dependencies.utils import get_parameterless_sub_dependant
from fastapi.routing import APIRoute
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from cloudoptics.audit import log as audit
from cloudoptics.identity import deps
from cloudoptics.platform.db import scope
from cloudoptics.platform.settings import Settings, get_settings

Sql = Callable[..., list[tuple[object, ...]]]
Policy = Callable[..., None]
CLASSES = (
    "email_log",
    "invites",
    "connect_invites",
    "signups",
    "exports",
    "metrics",
    "site_visits",
)


def _seed(owner_sql: Sql, tenant: uuid.UUID | None, ages_days: list[int], action: str) -> None:
    """The reviewer's seed: back-dated entries linked to the chain's head."""
    rows = owner_sql(
        "SELECT row_hash FROM audit_log WHERE tenant_id IS NOT DISTINCT FROM %s "
        "ORDER BY id DESC LIMIT 1",
        tenant,
    )
    prev = bytes(rows[0][0]) if rows else None  # type: ignore[arg-type]
    now = datetime.now(UTC)
    for n, days in enumerate(ages_days):
        at = now - timedelta(days=days)
        rec = {
            "tenant_id": str(tenant) if tenant else None,
            "actor_type": "system",
            "actor_id": None,
            "action": action,
            "target_type": None,
            "target_id": None,
            "before": None,
            "after": {"n": n},
            "occurred_at": at.astimezone(UTC).isoformat(),
        }
        digest = audit._row_hash(prev, rec)
        owner_sql(
            "INSERT INTO audit_log (tenant_id, actor_type, action, after, occurred_at, prev_hash, "
            "row_hash) VALUES (%s, 'system', %s, %s, %s, %s, %s)",
            tenant,
            action,
            json.dumps({"n": n}),
            at,
            prev,
            digest,
        )
        prev = digest


async def test_3a_4_review_poc1_the_app_role_cannot_forge_an_anchor_or_purge_the_audit_log(  # type: ignore[no-untyped-def]
    app, database, owner_sql: Sql, retention_policy: Policy
) -> None:
    """PoC 1: the app role wrote a forged anchor and deleted 400-, 45- and 60-day-old entries
    with the switch off, and the chain still verified. Now the anchor is refused, the purge
    does nothing while the class is off, and when it is on only entries past the year go."""
    t = uuid.uuid4()
    owner_sql(
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (%s, 'PoC', 'NG', 'NGN')",
        t,
    )
    _seed(owner_sql, t, [400, 45, 0], "test.entry")
    _seed(owner_sql, None, [60, 0], "support.grant_created")
    ids = owner_sql("SELECT id, row_hash FROM audit_log WHERE tenant_id = %s ORDER BY id", t)
    platform_old = owner_sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id IS NULL "
        "AND occurred_at < now() - interval '30 days'"
    )
    engine = create_async_engine(database["app"])
    try:
        async with AsyncSession(engine) as s:
            async with s.begin():
                who = (await s.execute(text("SELECT current_user"))).scalar_one()
                assert who == "cloudoptics_app"
            with pytest.raises(DBAPIError) as raised:
                async with s.begin():
                    await scope(s, tenant_id=t)
                    await audit.record(
                        s,
                        tenant_id=t,
                        actor=audit.Actor(type="system"),
                        action=audit.PURGE_ACTION,
                        target_type="audit_log",
                        after={
                            "throughId": ids[1][0],
                            "throughHash": bytes(ids[1][1]).hex(),  # type: ignore[arg-type]
                            "count": 2,
                            "totalPurged": 2,
                            "olderThan": "2001-01-01",
                        },
                    )
            assert getattr(raised.value.orig, "sqlstate", None) == "42501"
            with pytest.raises(DBAPIError) as raised:
                async with s.begin():
                    await s.execute(text("SELECT audit_purge_prefix(:t, :x)"), {"t": t, "x": 1})
            assert getattr(raised.value.orig, "sqlstate", None) == "42883"
            # The class is off (as seeded): the purge does nothing, for the workspace and for
            # the platform chain under the staff console.
            async with s.begin():
                await scope(s, tenant_id=t)
                assert (await audit.purge(s, t, apply=True)).status == "disabled"
                assert await audit.verify_chain(s, t)
            async with s.begin():
                await s.execute(text("SELECT set_config('app.support_console', 'on', true)"))
                with pytest.raises(DBAPIError) as raised:
                    async with s.begin_nested():
                        await audit.record(
                            s,
                            tenant_id=None,
                            actor=audit.Actor(type="system"),
                            action=audit.PURGE_ACTION,
                            after={"throughId": 1, "count": 1, "totalPurged": 1},
                        )
                assert getattr(raised.value.orig, "sqlstate", None) == "42501"
                row = (await s.execute(text("SELECT * FROM audit_purge(NULL, true)"))).one()
                assert tuple(row) == ("disabled", 0, None)
    finally:
        await engine.dispose()
    assert [
        r[0] for r in owner_sql("SELECT id FROM audit_log WHERE tenant_id = %s ORDER BY id", t)
    ] == [r[0] for r in ids]
    assert (
        owner_sql(
            "SELECT count(*) FROM audit_log WHERE tenant_id IS NULL "
            "AND occurred_at < now() - interval '30 days'"
        )
        == platform_old
    )

    # On, at the floor: only the 400-day-old entry goes; 45 days is far inside the year.
    retention_policy("audit", days=365)
    engine = create_async_engine(database["app"])
    try:
        async with AsyncSession(engine) as s, s.begin():
            await scope(s, tenant_id=t)
            result = await audit.purge(s, t, apply=True)
            assert (result.status, result.count, result.through_id) == ("removed", 1, ids[0][0])
            assert await audit.verify_chain(s, t)
    finally:
        await engine.dispose()
    left = owner_sql("SELECT id, action FROM audit_log WHERE tenant_id = %s ORDER BY id", t)
    assert [r[0] for r in left[:2]] == [ids[1][0], ids[2][0]]
    assert left[2][1] == audit.PURGE_ACTION


async def test_3a_4_review_poc2_the_app_role_purges_nothing_while_the_classes_are_off(  # type: ignore[no-untyped-def]
    app, database, owner_sql: Sql
) -> None:
    """PoC 2: with no scope, the app role purged every class across workspaces with a 25-hour
    cutoff of its own. Now it cannot choose a period, every class is off as seeded, and it
    cannot change the policy table."""
    tenant = uuid.uuid4()
    owner_sql(
        "INSERT INTO tenant (id, name, country_code, display_currency) "
        "VALUES (%s, 'PoC 2', 'NG', 'NGN')",
        tenant,
    )
    note = uuid.uuid4()
    owner_sql(
        "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, status, "
        "created_at) VALUES (%s, %s, 'digest', 'k', '{}', 'Digest', 'sent', "
        "now() - interval '3 years')",
        note,
        tenant,
    )
    url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as c:
        for cls in CLASSES:
            with pytest.raises(psycopg.errors.UndefinedFunction):
                c.execute("SELECT retention_purge(%s, now() - interval '25 hours', true)", (cls,))
            row = c.execute("SELECT outcome, affected FROM retention_purge(%s, true)", (cls,))
            assert row.fetchone() == ("disabled", 0), cls
        for statement in (
            "UPDATE retention_policy SET enabled = true",
            "UPDATE retention_policy SET period_days = 1 WHERE data_class = 'email_log'",
            "INSERT INTO retention_policy (data_class, decision, period_days) "
            "VALUES ('email_log', 'R8', 30)",
            "DELETE FROM retention_policy",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(statement)
        rows = c.execute("SELECT count(*) FROM retention_policy WHERE enabled").fetchone()
        assert rows == (0,)  # the app may read the table
        assert c.execute(
            "SELECT count(*) FROM retention_account_candidates('{}', 10)"
        ).fetchone() == (0,)
        assert c.execute("SELECT count(*) FROM audit_retention_chains()").fetchone() == (0,)
    assert owner_sql("SELECT 1 FROM notification WHERE id = %s", note) == [(1,)]


@pytest.fixture
def terms() -> Iterator[Settings]:
    settings = get_settings()
    saved = settings.model_dump()
    settings.terms_acceptance_required = True
    settings.terms_version = "2027-01-01"
    yield settings
    for k, v in saved.items():
        setattr(settings, k, v)


async def test_3a_4_review_poc3_staff_pass_the_terms_gate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, terms: Settings
) -> None:
    """PoC 3: the staff console answered 403 terms_not_accepted. Staff are exempt, and the
    console paths are exempt for everyone; customers still meet the gate."""
    email = f"staff-{secrets.token_hex(3)}@cloudoptics.example"
    terms.platform_admin_emails = email
    staff = await login(email, mfa=True)
    for path in ("/v1/admin/support-access", "/v1/admin/analytics/funnel"):
        r = await client.get(path, headers=staff)
        assert r.status_code == 200, (path, r.text)
    r = await client.post(
        "/v1/tenants", json={"name": "Staff Ltd", "countryCode": "NG"}, headers=staff
    )
    assert r.status_code == 201, r.text  # staff are not asked to accept customer terms

    customer = await login()
    r = await client.post(
        "/v1/tenants", json={"name": "Customer Ltd", "countryCode": "NG"}, headers=customer
    )
    assert r.status_code == 403 and r.json()["code"] == "terms_not_accepted"
    # A customer on a console path is refused by the staff check, not by the terms gate.
    r = await client.get("/v1/admin/support-access", headers=customer)
    assert r.status_code in (403, 404) and r.json().get("code") != "terms_not_accepted"


def _routes(
    routes: list[Any], deps_: tuple[Any, ...] = ()
) -> Iterator[tuple[str, APIRoute, tuple[Any, ...]]]:
    for r in routes:
        inner = getattr(r, "original_router", None)  # FastAPI's included router
        if inner is not None:
            ctx = r.include_context
            yield from _routes(inner.routes, deps_ + tuple(ctx.dependencies or ()))
        elif isinstance(r, APIRoute):
            yield r.path, r, deps_


def _signed_in(route: APIRoute, path: str, extra: tuple[Any, ...]) -> bool:
    def uses(dep: Any) -> bool:
        return any(d.call is deps.current_user or uses(d) for d in dep.dependencies)

    return uses(route.dependant) or any(
        uses(get_parameterless_sub_dependant(depends=d, path=path)) for d in extra
    )


# Every route a person who has not accepted the terms can still use, and why. A new route
# lands here only by a reviewed change to this list.
NO_SIGN_IN = {
    ("/healthz", "GET"),
    ("/readyz", "GET"),
    ("/v1/auth/config", "GET"),
    ("/v1/azure/consent", "GET"),
    ("/v1/cfn/callback", "POST"),
    ("/v1/connect-invite/open", "POST"),
    ("/v1/connect-invite/session", "GET"),
    ("/v1/connect-invite/session/aws/link", "POST"),
    ("/v1/connect-invite/session/aws/link/{intent_id}", "GET"),
    ("/v1/connect-invite/session/azure", "GET"),
    ("/v1/connect-invite/session/azure", "POST"),
    ("/v1/connect-invite/session/check", "POST"),
    ("/v1/connect-invite/session/digitalocean", "POST"),
    ("/v1/connect-invite/session/digitalocean/oauth", "GET"),
    ("/v1/connect-invite/session/digitalocean/oauth/callback", "POST"),
    ("/v1/connect-invite/session/digitalocean/oauth/start", "POST"),
    ("/v1/connect-invite/session/gcp", "GET"),
    ("/v1/connect-invite/session/gcp", "POST"),
    ("/v1/dev/token", "POST"),
    ("/v1/site/visits", "POST"),
}
SIGNED_IN_EXEMPT = {
    ("/v1/me", "GET"),
    ("/v1/me", "PATCH"),
    ("/v1/me", "DELETE"),
    ("/v1/me/terms", "POST"),
    ("/v1/admin/analytics/funnel", "GET"),
    ("/v1/admin/analytics/map-gate", "GET"),
    ("/v1/admin/analytics/site", "GET"),
    ("/v1/admin/costmap/acceptance", "GET"),
    ("/v1/admin/costmap/build-requests", "GET"),
    ("/v1/admin/costmap/build-requests/{request_id}", "GET"),
    ("/v1/admin/costmap/build-requests/{request_id}", "PATCH"),
    ("/v1/admin/costmap/reviews", "GET"),
    ("/v1/admin/costmap/reviews/{review_id}", "GET"),
    ("/v1/admin/costmap/reviews/{review_id}", "POST"),
    ("/v1/admin/fx/rates", "POST"),
    ("/v1/admin/support-access", "GET"),
    ("/v1/admin/support-access", "POST"),
    ("/v1/admin/support-access/{grant_id}/end", "POST"),
}


def test_3a_4_every_route_exempt_from_the_terms_gate_is_listed(app) -> None:  # type: ignore[no-untyped-def]
    no_sign_in, exempt, gated = set(), set(), set()
    for path, route, extra in _routes(app.routes):
        for method in route.methods:
            key = (path, method)
            if not _signed_in(route, path, extra):
                no_sign_in.add(key)
            elif deps.terms_exempt(path):
                exempt.add(key)
            else:
                gated.add(key)
    assert no_sign_in == NO_SIGN_IN
    assert exempt == SIGNED_IN_EXEMPT
    assert len(gated) > 100  # the rest of the API is behind the gate
    assert all(not deps.terms_exempt(p) for p, _ in gated)


async def test_3a_4_the_reviewers_open_paths_stay_open_with_terms_pending(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, terms: Settings
) -> None:
    customer = await login()
    assert (await client.get("/healthz")).status_code == 200
    assert (await client.get("/readyz")).status_code in (200, 503)
    for method, path, body in (
        ("POST", "/v1/cfn/callback", {}),
        ("POST", "/v1/site/visits", {}),
        ("GET", "/v1/me", None),
        ("POST", "/v1/me/terms", {"version": "2027-01-01"}),
    ):
        r = await client.request(method, path, json=body, headers=customer)
        assert r.status_code != 403, (path, r.text)
        assert "terms_not_accepted" not in r.text, path


async def test_3a_4_audit_entries_record_ids_not_email_addresses(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """S3: invitations, connect invitations, report recipients and budget recipients are
    audited by id or count from now on."""
    admin = await login()
    tenant = (
        await client.post(
            "/v1/tenants", json={"name": "No Emails Ltd", "countryCode": "NG"}, headers=admin
        )
    ).json()["id"]
    guest = f"guest-{secrets.token_hex(3)}@example.com"
    cloud = f"cloud-{secrets.token_hex(3)}@example.com"
    extra = f"report-{secrets.token_hex(3)}@example.com"
    base = f"/v1/tenants/{tenant}"
    r = await client.post(f"{base}/invites", json={"email": guest, "role": "viewer"}, headers=admin)
    assert r.status_code == 201, r.text
    revoke = await client.post(
        f"{base}/invites", json={"email": f"x{guest}", "role": "viewer"}, headers=admin
    )
    assert (
        await client.delete(f"{base}/invites/{revoke.json()['id']}", headers=admin)
    ).status_code == 204
    await client.get("/v1/me", headers=await login(guest))  # accepts the invitation
    r = await client.post(
        f"{base}/connect-invites", json={"email": cloud, "provider": "aws"}, headers=admin
    )
    assert r.status_code in (200, 201), r.text
    assert (
        await client.delete(f"{base}/connect-invites/{r.json()['id']}", headers=admin)
    ).status_code == 204
    r = await client.put(f"{base}/reports/settings", json={"emails": [extra]}, headers=admin)
    assert r.status_code == 200, r.text
    budget = await client.post(f"{base}/budgets", json={"name": "B", "amount": 10}, headers=admin)
    assert budget.status_code == 201, budget.text
    r = await client.patch(
        f"{base}/budgets/{budget.json()['id']}",
        json={"recipients": {"emails": [extra]}},
        headers=admin,
    )
    assert r.status_code == 200, r.text

    entries = owner_sql(
        "SELECT action, coalesce(before::text, '') || coalesce(after::text, '') FROM audit_log "
        "WHERE tenant_id = %s",
        tenant,
    )
    actions = {a for a, _ in entries}
    assert {
        "invite.created",
        "invite.revoked",
        "member.joined",
        "connect_invite.sent",
        "connect_invite.revoked",
        "report_settings.updated",
        "budget.updated",
    } <= actions
    for action, body in entries:
        for address in (guest, cloud, extra):
            assert address not in str(body), action
    [(after,)] = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id = %s AND action = 'budget.updated'", tenant
    )
    assert after == {"recipients": {"emailCount": 1}}
