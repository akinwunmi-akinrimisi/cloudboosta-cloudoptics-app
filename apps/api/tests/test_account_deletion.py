"""A person deletes their account; idle accounts are erased (ADR-027 §4; UK GDPR Art 17; R5).

The sign-in at WorkOS is deleted after the erasure commits, by a job reading an outbox row
(transactional outbox): the tests call that job's function directly (inline jobs)."""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta

import httpx
import psycopg
import pytest
from conftest import ADMIN_URL, _with_db
from httpx import AsyncClient
from psycopg import sql
from sqlalchemy import text

from cloudoptics.identity import account
from cloudoptics.identity.auth import ProviderError
from cloudoptics.platform import keys
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings
from cloudoptics.privacy import retention

Sql = Callable[..., list[tuple[object, ...]]]
Policy = Callable[..., None]
OUTBOX = "SELECT id, subject, attempts FROM account_provider_outbox WHERE user_id = %s"

ACCOUNT = "SELECT email::text, display_name, auth_subject, deleted_at FROM app_user WHERE id = %s"


async def _person(client: AsyncClient, login, email: str | None = None) -> tuple[dict, dict]:  # type: ignore[no-untyped-def]
    headers = await login(email)
    me = (await client.get("/v1/me", headers=headers)).json()
    return headers, me


async def _workspace(client: AsyncClient, headers: dict, name: str) -> str:
    r = await client.post("/v1/tenants", json={"name": name, "countryCode": "NG"}, headers=headers)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def _join(owner_sql: Sql, tenant: str, user: str, role: str) -> None:
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) VALUES (%s, %s, %s)", tenant, user, role
    )


def _export(owner_sql: Sql, tenant: str, user: str) -> str:
    export = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO export_job (id, tenant_id, requested_by, kind, file_name) "
        "VALUES (%s, %s, %s, 'costs', 'costs.csv')",
        export,
        tenant,
        user,
    )
    return export


async def _delete(client: AsyncClient, headers: dict, email: str) -> httpx.Response:
    return await client.request("DELETE", "/v1/me", json={"confirmEmail": email}, headers=headers)


async def test_3a_4_a_member_deletes_their_account(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    admin, boss = await _person(client, login)
    tenant = await _workspace(client, admin, "Erase Co")
    alice, me = await _person(client, login)
    _join(owner_sql, tenant, me["id"], "member")
    own, others = _export(owner_sql, tenant, me["id"]), _export(owner_sql, tenant, boss["id"])
    before = owner_sql(ACCOUNT, me["id"])[0]

    wrong = await _delete(client, alice, "someone-else@example.com")
    assert wrong.status_code == 422 and wrong.json()["code"] == "confirmation_mismatch"
    assert owner_sql(ACCOUNT, me["id"])[0] == before

    r = await _delete(client, alice, f"  {me['email'].upper()} ")
    assert r.status_code == 204, r.text

    email, name, subject, deleted_at = owner_sql(ACCOUNT, me["id"])[0]
    assert (email, name, subject) == (
        f"deleted+{me['id']}@deleted.invalid",
        None,
        f"deleted|{me['id']}",
    )
    assert deleted_at is not None
    assert owner_sql("SELECT 1 FROM membership WHERE user_id = %s", me["id"]) == []
    assert owner_sql("SELECT id::text FROM export_job WHERE id IN (%s, %s)", own, others) == [
        (others,)
    ]
    [left] = owner_sql(
        "SELECT actor_id::text, before, after FROM audit_log WHERE tenant_id = %s "
        "AND action = 'member.left'",
        tenant,
    )
    assert left == (
        me["id"],
        {"role": "member"},
        {"reason": "account_deleted", "exportsDeleted": 1},
    )
    [gone] = owner_sql(
        "SELECT actor_id::text, after FROM audit_log WHERE tenant_id IS NULL "
        "AND action = 'account.deleted' AND target_id = %s",
        me["id"],
    )
    assert gone == (
        me["id"],
        {"reason": "requested", "workspacesLeft": 1, "signIn": "queued"},
    )

    page = (await client.get(f"/v1/tenants/{tenant}/audit-log", headers=admin)).json()
    assert page["verified"] is True
    actors = [e["actor"] for e in page["entries"] if e["action"] == "member.left"]
    assert actors == [{"type": "user", "email": None, "name": "Deleted user"}]
    members = (await client.get(f"/v1/tenants/{tenant}/members", headers=admin)).json()
    assert me["id"] not in {m["userId"] for m in members}

    # The sign-in ID is gone from the row; only its keyed hash and the time stay.
    [(digest,)] = owner_sql("SELECT deleted_subject_hash FROM app_user WHERE id = %s", me["id"])
    assert bytes(digest) == keys.subject_hash(f"dev|{me['email'].lower()}")  # type: ignore[arg-type]
    # A token issued before the deletion is refused: it does not re-create the account.
    stale = await client.get("/v1/me", headers=alice)
    assert stale.status_code == 401 and stale.json()["code"] == "account_deleted"
    assert stale.headers["www-authenticate"] == 'Bearer error="invalid_token"'
    assert owner_sql("SELECT count(*) FROM app_user WHERE email = %s", me["email"]) == [(0,)]
    # A sign-in after the deletion (a token issued later) may start a new, empty account.
    owner_sql(
        "UPDATE app_user SET deleted_at = deleted_at - interval '2 seconds' WHERE id = %s",
        me["id"],
    )
    later = await login(me["email"])
    again = (await client.get("/v1/me", headers=later)).json()
    assert again["id"] != me["id"] and again["memberships"] == []


async def test_3a_4_the_last_admin_cannot_leave_a_workspace_without_an_admin(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    sole, me = await _person(client, login)
    alone = await _workspace(client, sole, "Only Me Ltd")
    shared = await _workspace(client, sole, "Two Admins Ltd")
    _, them = await _person(client, login)
    _join(owner_sql, shared, them["id"], "admin")
    _join(owner_sql, alone, them["id"], "member")  # a member, not an admin, does not count
    before = owner_sql(ACCOUNT, me["id"])[0]
    entries = owner_sql("SELECT count(*) FROM audit_log WHERE tenant_id IN (%s, %s)", alone, shared)

    r = await _delete(client, sole, me["email"])

    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "last_admin"
    assert "Only Me Ltd" in body["title"] and "Two Admins Ltd" not in body["title"]
    assert owner_sql(ACCOUNT, me["id"])[0] == before
    roles = owner_sql("SELECT tenant_id::text, role FROM membership WHERE user_id = %s", me["id"])
    assert sorted(roles) == sorted([(alone, "admin"), (shared, "admin")])
    assert (
        owner_sql("SELECT count(*) FROM audit_log WHERE tenant_id IN (%s, %s)", alone, shared)
        == entries
    )

    # Promoting the member lets the person go.
    r = await client.patch(
        f"/v1/tenants/{alone}/members/{them['id']}", json={"role": "admin"}, headers=sole
    )
    assert r.status_code == 204, r.text
    r = await _delete(client, sole, me["email"])
    assert r.status_code == 204, r.text
    assert owner_sql("SELECT 1 FROM membership WHERE user_id = %s", me["id"]) == []


async def test_3a_4_the_last_admin_may_leave_a_workspace_being_deleted(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    sole, me = await _person(client, login)
    tenant = await _workspace(client, sole, "Closing Down Ltd")
    r = await client.post(
        f"/v1/tenants/{tenant}/deletion", json={"confirmName": "Closing Down Ltd"}, headers=sole
    )
    assert r.status_code == 202, r.text
    r = await _delete(client, sole, me["email"])
    assert r.status_code == 204, r.text
    assert owner_sql(
        "SELECT status FROM data_deletion WHERE tenant_id = %s AND kind = 'tenant'", tenant
    ) == [("scheduled",)]


async def test_3a_4_a_failure_after_the_erasure_leaves_everything_and_calls_no_one(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer PoC 4 (provider deleted, then the local erasure rolled back), now: the
    provider is never called inside the request, so a rollback leaves nothing half-done."""
    admin, _ = await _person(client, login)
    tenant = await _workspace(client, admin, "Order Co")
    bob, me = await _person(client, login)
    _join(owner_sql, tenant, me["id"], "viewer")
    before = owner_sql(ACCOUNT, me["id"])[0]
    calls: list[str] = []

    async def provider(subject: str) -> str:
        calls.append(subject)
        return "deleted"

    monkeypatch.setattr(account, "delete_at_provider", provider)
    monkeypatch.setattr(account, "ERASE_SELF", text("SELECT (1/0) = 1"))  # any later failure
    with pytest.raises(Exception):  # noqa: B017 - the request fails inside the app
        await _delete(client, bob, me["email"])

    assert calls == []
    assert owner_sql(ACCOUNT, me["id"])[0] == before
    assert owner_sql("SELECT role FROM membership WHERE user_id = %s", me["id"]) == [("viewer",)]
    assert owner_sql(OUTBOX, me["id"]) == []


# --- The WorkOS call --------------------------------------------------------------------------


class FakeWorkOS:
    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.answers: list[int | Exception] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)


@pytest.fixture
def workos_api() -> Iterator[FakeWorkOS]:
    """A fake WorkOS API; the sign-in mode stays as it is (tests sign in with dev tokens
    first, then switch ``auth_mode`` to ``oidc`` before the provider call)."""
    settings = get_settings()
    saved = settings.model_dump()
    settings.workos_client_id = "client_test"
    settings.workos_api_key = "sk_test_value"
    settings.workos_api_base = "https://workos.test/"
    fake = FakeWorkOS()
    account.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
    yield fake
    account.set_http_client(None)
    for k, v in saved.items():
        setattr(settings, k, v)


@pytest.fixture
def workos(workos_api: FakeWorkOS) -> FakeWorkOS:
    get_settings().auth_mode = "oidc"
    return workos_api


async def test_3a_4_the_sign_in_is_deleted_at_workos(workos: FakeWorkOS) -> None:
    workos.answers.extend([204, 200, 404, 500, 401, httpx.ConnectError("refused")])
    subject = "workos|user_01E4ZCR3C56J083X43JQXF3JK5"
    assert await account.delete_at_provider(subject) == "deleted"
    request = workos.seen[0]
    assert request.method == "DELETE"
    assert str(request.url) == (
        "https://workos.test/user_management/users/user_01E4ZCR3C56J083X43JQXF3JK5"
    )
    assert request.headers["authorization"] == "Bearer sk_test_value"
    assert await account.delete_at_provider(subject) == "deleted"
    assert await account.delete_at_provider(subject) == "already_gone"
    for _ in range(3):
        with pytest.raises(ProviderError) as raised:
            await account.delete_at_provider(subject)
        assert "sk_test" not in str(raised.value)
    assert len(workos.seen) == 6


async def test_3a_4_without_the_workos_api_an_owner_removes_the_sign_in(
    workos: FakeWorkOS,
) -> None:
    for subject in ("oidc|abc", "workos|user_../../organizations", "workos|"):
        assert await account.delete_at_provider(subject) == "owner_step"
    get_settings().workos_api_key = ""
    assert await account.delete_at_provider("workos|user_01") == "owner_step"
    get_settings().auth_mode = "dev"
    assert await account.delete_at_provider("workos|user_01") == "not_applicable"
    assert workos.seen == []


# --- Idle accounts (R5) -----------------------------------------------------------------------


async def test_3a_4_idle_accounts_without_a_workspace_are_erased(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, retention_policy: Policy
) -> None:
    settings = get_settings()
    saved = settings.model_dump()
    staff_email = f"staff-{uuid.uuid4().hex[:6]}@example.com"
    _, idle = await _person(client, login)
    _, staff = await _person(client, login, staff_email)
    member_headers, member = await _person(client, login)
    await _workspace(client, member_headers, "Still Here Ltd")
    _, recent = await _person(client, login)
    _, edge = await _person(client, login)
    for who in (idle, staff, member):
        owner_sql(
            "UPDATE app_user SET last_seen_at = now() - interval '400 days' WHERE id = %s",
            who["id"],
        )
    owner_sql(
        "UPDATE app_user SET last_seen_at = now() - interval '364 days' WHERE id = %s", edge["id"]
    )

    try:
        settings.platform_admin_emails = staff_email.upper()
        settings.retention_purge_enabled = True
        retention_policy("accounts", days=365)
        mine = {idle["id"], staff["id"], member["id"], recent["id"], edge["id"]}

        outcome = {o.name: o for o in await retention.run(settings=settings)}["accounts"]
        assert outcome.dry_run and outcome.decision == "R5"
        assert set(outcome.ids) & mine == {idle["id"]}
        assert owner_sql(ACCOUNT, idle["id"])[0][3] is None

        settings.retention_purge_dry_run = False
        outcome = {o.name: o for o in await retention.run(settings=settings)}["accounts"]
        assert outcome.status == "removed"
        assert set(outcome.ids) & mine == {idle["id"]}
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)

    assert owner_sql(ACCOUNT, idle["id"])[0][:3] == (
        f"deleted+{idle['id']}@deleted.invalid",
        None,
        f"deleted|{idle['id']}",
    )
    for kept in (staff, member, recent, edge):
        assert owner_sql(ACCOUNT, kept["id"])[0][3] is None
    [entry] = owner_sql(
        "SELECT actor_type, after FROM audit_log WHERE tenant_id IS NULL "
        "AND action = 'account.deleted' AND target_id = %s",
        idle["id"],
    )
    assert entry == ("system", {"reason": "retention", "signIn": "queued"})
    [(outbox_id, subject, _)] = owner_sql(OUTBOX, idle["id"])
    assert subject == f"dev|{idle['email'].lower()}"
    assert await account.delete_sign_in(outbox_id) == "not_applicable"  # type: ignore[arg-type]
    assert owner_sql(OUTBOX, idle["id"]) == []


async def test_3a_4_an_account_that_signs_in_meanwhile_is_kept(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, retention_policy: Policy
) -> None:
    _, me = await _person(client, login)
    user = uuid.UUID(me["id"])
    subject = str(owner_sql("SELECT auth_subject FROM app_user WHERE id = %s", me["id"])[0][0])
    owner_sql(
        "UPDATE app_user SET last_seen_at = now() - interval '31 days' WHERE id = %s", me["id"]
    )
    assert not await account.erase_idle(user, subject, [])  # the class is off, as seeded
    retention_policy("accounts", days=30, dry_run=True)
    assert not await account.erase_idle(user, subject, [])  # a dry run erases nothing
    retention_policy("accounts", days=30)
    await client.get("/v1/me", headers=await login(me["email"]))  # signs in meanwhile
    assert not await account.erase_idle(user, subject, [])
    owner_sql(
        "UPDATE app_user SET last_seen_at = now() - interval '31 days' WHERE id = %s", me["id"]
    )
    assert await account.erase_idle(user, subject, [])
    assert not await account.erase_idle(user, subject, [])  # once


async def test_3a_4_signing_in_records_when(client: AsyncClient, login, owner_sql: Sql) -> None:  # type: ignore[no-untyped-def]
    headers, me = await _person(client, login)
    owner_sql(
        "UPDATE app_user SET last_seen_at = now() - interval '9 days' WHERE id = %s", me["id"]
    )
    await client.get("/v1/me", headers=headers)
    [(age,)] = owner_sql("SELECT now() - last_seen_at FROM app_user WHERE id = %s", me["id"])
    assert age < timedelta(minutes=5)  # type: ignore[operator]


async def test_3a_4_the_app_role_cannot_tombstone_someone_else(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    from sqlalchemy.exc import DBAPIError

    _, me = await _person(client, login)
    _, other = await _person(client, login)
    async with get_sessionmaker()() as s:
        with pytest.raises(DBAPIError):
            async with s.begin():
                await s.execute(
                    text("SELECT app_user_tombstone(:u, :h)"), {"u": other["id"], "h": b"x" * 32}
                )
        async with s.begin():
            await scope(s, user_id=uuid.UUID(me["id"]))
            # Erasing oneself still needs leaving every workspace first; here there is none.
            erased = await s.execute(text("SELECT app_user_erase_self(:h)"), {"h": b"\x01" * 32})
            assert erased.scalar_one() is not None
    assert owner_sql(ACCOUNT, other["id"])[0][3] is None
    assert owner_sql(ACCOUNT, me["id"])[0][3] is not None


SIGN_IN = text("SELECT outcome FROM app_user_sign_in(:id, :sub, :email, NULL, true, :h, :iat)")


async def test_3a_4_a_token_from_before_the_deletion_or_without_iat_is_refused(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """RFC 7519 §4.1.6: ``iat`` is optional, so a token without one counts as issued before."""
    _, me = await _person(client, login)
    digest = secrets.token_bytes(32)
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, user_id=uuid.UUID(me["id"]))
        await s.execute(text("SELECT app_user_erase_self(:h)"), {"h": digest})
    [(deleted_at,)] = owner_sql("SELECT deleted_at FROM app_user WHERE id = %s", me["id"])
    sub = f"dev|again-{secrets.token_hex(4)}"
    cases = [
        (digest, None, "account_deleted"),
        (digest, deleted_at - timedelta(seconds=1), "account_deleted"),
        (digest, deleted_at + timedelta(seconds=1), "ok"),
        (secrets.token_bytes(32), None, "ok"),
    ]
    for h, iat, expected in cases:
        async with get_sessionmaker()() as s:
            trans = await s.begin()
            row = await s.execute(
                SIGN_IN,
                {
                    "id": uuid.uuid4(),
                    "sub": sub,
                    "email": f"{sub[4:]}@example.com",
                    "h": h,
                    "iat": iat,
                },
            )
            assert row.scalar_one() == expected, (iat, expected)
            await trans.rollback()


# --- The sign-in at WorkOS, after the commit (transactional outbox, S1) ---------------------

WORKOS_SUBJECT = "workos|user_01E4ZCR3C56J083X43JQXF3JK5"


async def _deleted(client: AsyncClient, login, owner_sql: Sql) -> tuple[dict, uuid.UUID]:  # type: ignore[no-untyped-def]
    """A person who deleted their account; their outbox row, pointed at a WorkOS user."""
    headers, me = await _person(client, login)
    r = await _delete(client, headers, me["email"])
    assert r.status_code == 204, r.text
    [(outbox_id, subject, attempts)] = owner_sql(OUTBOX, me["id"])
    assert (subject, attempts) == (f"dev|{me['email'].lower()}", 0)
    owner_sql(
        "UPDATE account_provider_outbox SET subject = %s WHERE id = %s", WORKOS_SUBJECT, outbox_id
    )
    return me, outbox_id  # type: ignore[return-value]


async def test_3a_4_workos_failing_leaves_the_erasure_done_and_the_job_retries(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, workos_api: FakeWorkOS
) -> None:
    me, outbox_id = await _deleted(client, login, owner_sql)
    # Erased and committed before WorkOS is asked anything.
    assert owner_sql(ACCOUNT, me["id"])[0][0] == f"deleted+{me['id']}@deleted.invalid"
    assert workos_api.seen == []
    [(after,)] = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id IS NULL AND action = 'account.deleted' "
        "AND target_id = %s",
        me["id"],
    )
    assert after == {"reason": "requested", "workspacesLeft": 0, "signIn": "queued"}

    get_settings().auth_mode = "oidc"
    workos_api.answers.extend([500, httpx.ConnectError("refused"), 404])
    for expected in ("returned 500", "failed: ConnectError"):
        with pytest.raises(ProviderError):  # Procrastinate retries the job on this
            await account.delete_sign_in(outbox_id)
        [(attempts, error, wait)] = owner_sql(
            "SELECT attempts, last_error, next_attempt_at - now() FROM account_provider_outbox "
            "WHERE id = %s",
            outbox_id,
        )
        assert expected in str(error)
        assert "sk_test" not in str(error)
    # Backoff: 2^attempts minutes after the second failure.
    assert attempts == 2
    assert timedelta(minutes=3) < wait <= timedelta(minutes=4)  # type: ignore[operator]
    assert owner_sql(ACCOUNT, me["id"])[0][3] is not None  # still erased

    assert await account.delete_sign_in(outbox_id) == "already_gone"  # 404 means done
    assert owner_sql(OUTBOX, me["id"]) == []
    [(after,)] = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id IS NULL "
        "AND action = 'account.sign_in_deleted' AND target_id = %s",
        me["id"],
    )
    assert after == {"signIn": "already_gone"}
    assert [r.method for r in workos_api.seen] == ["DELETE"] * 3


async def test_3a_4_the_provider_job_is_idempotent(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, workos_api: FakeWorkOS
) -> None:
    me, outbox_id = await _deleted(client, login, owner_sql)
    get_settings().auth_mode = "oidc"
    workos_api.answers.extend([204])
    assert await account.delete_sign_in(outbox_id) == "deleted"
    # A second job for the same row (a duplicate delivery) finds nothing and calls no one.
    assert await account.delete_sign_in(outbox_id) is None
    assert len(workos_api.seen) == 1
    assert (
        len(
            owner_sql(
                "SELECT 1 FROM audit_log "
                "WHERE action = 'account.sign_in_deleted' AND target_id = %s",
                me["id"],
            )
        )
        == 1
    )


async def test_3a_4_a_crash_between_commit_and_job_is_recovered_by_the_sweep(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inline jobs queue nothing after the commit: exactly a process that died between the
    commit and the job. The sweep finds the row and queues a try; the try completes it."""
    from cloudoptics.privacy import jobs as privacy_jobs

    _, me = await _person(client, login)
    headers = await login(me["email"])
    assert (await _delete(client, headers, me["email"])).status_code == 204
    [(outbox_id, _, _)] = owner_sql(OUTBOX, me["id"])
    queued: list[uuid.UUID] = []

    async def defer(app: object, oid: uuid.UUID, delay: int = 0) -> None:
        queued.append(oid)

    monkeypatch.setattr(account, "defer_sign_in_deletion", defer)
    assert await privacy_jobs.sign_in_sweep(0) >= 1
    assert outbox_id in queued
    assert await privacy_jobs.sign_in_delete(str(outbox_id)) == "not_applicable"
    assert owner_sql(OUTBOX, me["id"]) == []
    # Retried on provider errors only, with backoff.
    assert privacy_jobs.SIGN_IN_RETRY.retry_exceptions == {ProviderError}
    assert privacy_jobs.SIGN_IN_RETRY.exponential_wait == 4
    assert privacy_jobs.sign_in_delete.retry_strategy is privacy_jobs.SIGN_IN_RETRY


async def test_3a_4_no_lock_is_held_while_workos_is_called(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, database: dict[str, str], workos_api: FakeWorkOS
) -> None:
    me, outbox_id = await _deleted(client, login, owner_sql)
    get_settings().auth_mode = "oidc"
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        with psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True) as conn:
            for table, key in (("account_provider_outbox", outbox_id), ("app_user", me["id"])):
                # NOWAIT fails at once if any transaction holds the row.
                lock = sql.SQL("SELECT 1 FROM {} WHERE id = %s FOR UPDATE NOWAIT")
                conn.execute(lock.format(sql.Identifier(table)), (key,))
            seen["idle_in_transaction"] = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND usename = 'cloudoptics_app' AND state LIKE 'idle in transaction%%'"
            ).fetchone()
            # The claim is a lease: the sweep does not queue this row while it is out.
            seen["due"] = conn.execute(
                "SELECT count(*) FROM account_provider_outbox WHERE id = %s "
                "AND next_attempt_at <= now()",
                (outbox_id,),
            ).fetchone()
        return httpx.Response(204)

    account.set_http_client(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await account.delete_sign_in(outbox_id) == "deleted"
    assert seen == {"idle_in_transaction": (0,), "due": (0,)}


async def test_3a_4_deleting_an_account_removes_its_invitations(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """S3: the invitations the person accepted and those addressed to their email go with the
    account; others' invitations stay."""
    admin, _ = await _person(client, login)
    tenant = await _workspace(client, admin, "Invites Ltd")
    other_admin, _ = await _person(client, login)
    other = await _workspace(client, other_admin, "Other Invites Ltd")
    guest = f"guest-{uuid.uuid4().hex[:6]}@example.com"
    stranger = f"stranger-{uuid.uuid4().hex[:6]}@example.com"
    for headers, t, email in ((admin, tenant, guest), (admin, tenant, stranger)):
        r = await client.post(
            f"/v1/tenants/{t}/invites", json={"email": email, "role": "viewer"}, headers=headers
        )
        assert r.status_code == 201, r.text
    guest_headers = await login(guest)
    me = (await client.get("/v1/me", headers=guest_headers)).json()  # accepts the invitation
    assert [m["tenantId"] for m in me["memberships"]] == [tenant]
    r = await client.post(  # sent after: still open, addressed to them
        f"/v1/tenants/{other}/invites", json={"email": guest, "role": "viewer"}, headers=other_admin
    )
    assert r.status_code == 201, r.text
    invites = "SELECT count(*) FROM invite WHERE email = %s"
    assert owner_sql(invites, guest) == [(2,)]

    assert (await _delete(client, guest_headers, guest)).status_code == 204

    assert owner_sql(invites, guest) == [(0,)]
    assert owner_sql("SELECT count(*) FROM invite WHERE accepted_by = %s", me["id"]) == [(0,)]
    assert owner_sql(invites, stranger) == [(1,)]


async def test_3a_4_a_cached_profile_in_another_process_does_not_bring_the_account_back(  # type: ignore[no-untyped-def]
    client: AsyncClient, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S2: ``forget()`` clears one process's cache. Another process still holds the profile
    and verifies the old token without asking WorkOS; the database refuses it anyway."""
    import time

    import test_workos_auth as workos_tokens

    from cloudoptics.identity import auth

    sub = f"user_01{uuid.uuid4().hex[:12].upper()}"
    email = f"cached-{uuid.uuid4().hex[:6]}@example.com"

    lookups: list[str] = []

    def profile(request: httpx.Request) -> httpx.Response:
        lookups.append(request.url.path)
        return httpx.Response(200, json={"id": sub, "email": email, "email_verified": True})

    other_process = workos_tokens.verifier(profile)
    settings = get_settings()
    saved = settings.model_dump()
    try:
        settings.auth_mode = "oidc"
        settings.workos_client_id = workos_tokens.CLIENT_ID
        settings.workos_api_key = "sk_test_key"
        monkeypatch.setattr(auth, "get_verifier", lambda: other_process)
        old = {"Authorization": "Bearer " + workos_tokens.token(sub=sub, iat=int(time.time()) - 5)}
        me = (await client.get("/v1/me", headers=old)).json()
        assert me["email"] == email
        assert (await _delete(client, old, email)).status_code == 204
        assert sub in other_process._profiles  # nobody told this process

        r = await client.get("/v1/me", headers=old)
        assert r.status_code == 401 and r.json()["code"] == "account_deleted"
        assert lookups == [f"/user_management/users/{sub}"]  # the second answer came from cache
        assert owner_sql("SELECT count(*) FROM app_user WHERE email = %s", email) == [(0,)]
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)
