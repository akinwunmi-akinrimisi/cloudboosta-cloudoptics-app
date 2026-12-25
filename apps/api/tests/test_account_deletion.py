"""A person deletes their account; idle accounts are erased (ADR-027 §4; UK GDPR Art 17; R5).

The sign-in at WorkOS is deleted after the erasure commits, by a job reading an outbox row
(transactional outbox): the tests call that job's function directly (inline jobs)."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta

import httpx
import procrastinate
import psycopg
import pytest
from conftest import ADMIN_URL, _with_db
from httpx import AsyncClient
from psycopg import sql
from sqlalchemy import text
from test_invites import Outbox

from cloudoptics.identity import account
from cloudoptics.identity.auth import ProviderError
from cloudoptics.notifications.email import set_mailer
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
    # While the sign-in's deletion at the provider is pending, a new token is refused too.
    owner_sql(
        "UPDATE app_user SET deleted_at = deleted_at - interval '2 seconds' WHERE id = %s",
        me["id"],
    )
    pending = await client.get("/v1/me", headers=await login(me["email"]))
    assert pending.status_code == 401 and pending.json()["code"] == "account_deleted"
    # Once it is done (local tokens: nothing to delete), a session begun after that may start
    # a new, empty account.
    [(outbox_id, _, _)] = owner_sql(OUTBOX, me["id"])
    assert await account.delete_sign_in(outbox_id) == "not_applicable"  # type: ignore[arg-type]
    owner_sql(
        "UPDATE app_user SET sign_in_deleted_at = sign_in_deleted_at - interval '6 minutes' "
        "WHERE id = %s",
        me["id"],
    )
    later = await login(me["email"])
    again = (await client.get("/v1/me", headers=later)).json()
    assert again["id"] != me["id"] and again["memberships"] == []


# One of the person's own requests holds their app_user row (the day's last_seen_at touch, or a
# changed sign-in: FOR NO KEY UPDATE; a foreign key check, such as a recommendation event's
# actor_id: FOR KEY SHARE, as PostgreSQL 16 ri_triggers.c takes it) and then writes an audit
# entry in a workspace, which takes that workspace's chain lock (audit/log.py).
HELD_BY_ANOTHER_REQUEST = {
    "the day's touch": "UPDATE app_user SET last_seen_at = now() WHERE id = %s",
    "a foreign key check": (
        "SELECT 1 FROM ONLY public.app_user x WHERE x.id = %s FOR KEY SHARE OF x"
    ),
}
CHAIN_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('audit:' || %s, 0))"
WAITING_ON_A_LOCK = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = 'cloudoptics_app' AND wait_event_type = 'Lock'"
)


@pytest.mark.parametrize("held", sorted(HELD_BY_ANOTHER_REQUEST))
async def test_3a_4_deleting_an_account_does_not_deadlock_with_the_persons_other_requests(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, database: dict[str, str], held: str
) -> None:
    """Review of PR #200 (e81b1c2), the reviewer's probe: DELETE /v1/me wrote ``member.left``
    (the workspace's chain lock) and then waited for the person's row in the tombstone, while
    another of their requests held that row and waited for the same chain lock: PostgreSQL
    aborted one of them (40P01). The deletion now locks the row first, in the tombstone's mode,
    before any audit entry: it waits for the other request, which finishes, and then deletes."""
    admin, _ = await _person(client, login)
    tenant = await _workspace(client, admin, "Lock Order Ltd")
    headers, me = await _person(client, login)
    _join(owner_sql, tenant, me["id"], "member")
    owner_url = _with_db(ADMIN_URL, database["name"])
    async with (
        await psycopg.AsyncConnection.connect(owner_url) as other,
        await psycopg.AsyncConnection.connect(owner_url, autocommit=True) as watch,
    ):
        await other.execute("SET statement_timeout = '10s'")
        await other.execute(HELD_BY_ANOTHER_REQUEST[held], (me["id"],))
        deleting = asyncio.create_task(_delete(client, headers, me["email"]))
        for _ in range(200):  # until the deletion waits for a lock (the row, held above)
            row = await (await watch.execute(WAITING_ON_A_LOCK)).fetchone()
            if row and row[0]:
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("the deletion never waited for the row")
        try:
            await other.execute(CHAIN_LOCK, (tenant,))  # its audit entry in the workspace
            await other.commit()
            outcome = "committed"
        except psycopg.errors.DeadlockDetected:
            outcome = "deadlock"
            await other.rollback()
        r = await deleting
    assert outcome == "committed"
    assert r.status_code == 204, r.text
    assert owner_sql("SELECT deleted_at IS NOT NULL FROM app_user WHERE id = %s", me["id"]) == [
        (True,)
    ]


# Holding the workspace's membership rows pauses DELETE /v1/me after it has locked the person's
# row and before its first audit entry: its next step locks them (LOCK_ROLES, FOR UPDATE).
HOLD_ROLES = "SELECT 1 FROM membership WHERE tenant_id = %s FOR SHARE"


async def _until_waiting(watch: psycopg.AsyncConnection, n: int, what: str) -> None:
    for _ in range(250):
        row = await (await watch.execute(WAITING_ON_A_LOCK)).fetchone()
        if row and row[0] >= n:
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"{what} never waited for a lock")


async def _race_the_deletion(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    database: dict[str, str],
    tenant: str,
    headers: dict,
    email: str,
    request,
) -> tuple[httpx.Response, httpx.Response]:
    """DELETE /v1/me locks the person's row and waits (HOLD_ROLES); ``request`` then runs
    until it waits for that row too (a foreign key check); then the deletion goes on. Both
    responses, or the exception either request raised (DeadlockDetected)."""
    owner_url = _with_db(ADMIN_URL, database["name"])
    async with (
        await psycopg.AsyncConnection.connect(owner_url) as hold,
        await psycopg.AsyncConnection.connect(owner_url, autocommit=True) as watch,
    ):
        await hold.execute("SET statement_timeout = '10s'")
        await hold.execute(HOLD_ROLES, (tenant,))
        deleting = asyncio.create_task(_delete(client, headers, email))
        await _until_waiting(watch, 1, "the deletion")
        other = asyncio.create_task(request())
        await _until_waiting(watch, 2, "the other request")
        await hold.commit()
        done = await asyncio.gather(deleting, other, return_exceptions=True)
    for outcome in done:
        if isinstance(outcome, BaseException):
            raise outcome
    return done[0], done[1]  # type: ignore[return-value]


def _recommendation(owner_sql: Sql, tenant: str, assignee: str | None = None) -> str:
    rec = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, rule_version, "
        "rule_config, generation_id, provider_account_id, region_id, resource_id, title, "
        "cost_now_usd_month, cost_after_usd_month, savings_basis, effort, reversibility, "
        "risk_score, risk_level, confidence, priority_score, engine_version, status, "
        "assignee_id) VALUES (%s, %s, %s, 'delete_unattached_volume', 'R1_unattached_ebs', 1, "
        "'{}', 1, '111122223333', 'eu-west-2', %s, 'Delete a volume', 10, 0, 'list_price', "
        "'S', 'with_snapshot', 10, 'low', 'high', 10, 'test', %s, %s)",
        rec,
        tenant,
        rec,
        f"vol-{rec[:8]}",
        "assigned" if assignee else "new",
        assignee,
    )
    return rec


async def test_3a_4_deleting_an_account_does_not_deadlock_with_a_bulk_assignment_to_them(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, database: dict[str, str]
) -> None:
    """Review of PR #200 (c153fc1): an admin's bulk change gave the first recommendation (already
    the person's) only a new status and wrote its audit entry (the workspace's chain lock), then
    set the second one's assignee to the person (a foreign key check on their row). Against the
    deletion's order (the row, then ``member.left``'s chain lock) PostgreSQL aborted one of the
    two (40P01). The bulk change now writes its audit entries after every item's own writes."""
    admin, _ = await _person(client, login)
    tenant = await _workspace(client, admin, "Bulk Order Ltd")
    headers, me = await _person(client, login)
    _join(owner_sql, tenant, me["id"], "member")
    first = _recommendation(owner_sql, tenant, assignee=me["id"])
    second = _recommendation(owner_sql, tenant)

    async def bulk() -> httpx.Response:
        return await client.post(
            f"/v1/tenants/{tenant}/recommendations/bulk",
            json={"ids": [first, second], "assigneeId": me["id"], "status": "in_progress"},
            headers=admin,
        )

    deleted, changed = await _race_the_deletion(
        client, database, tenant, headers, me["email"], bulk
    )

    assert deleted.status_code == 204, deleted.text
    assert changed.status_code == 200, changed.text
    assert changed.json() == {"updated": 2}
    assert owner_sql("SELECT deleted_at IS NOT NULL FROM app_user WHERE id = %s", me["id"]) == [
        (True,)
    ]
    assert owner_sql(
        "SELECT action, target_id FROM audit_log WHERE tenant_id = %s "
        "AND action LIKE 'recommendation.%%' ORDER BY id",
        tenant,
    ) == [
        ("recommendation.status_changed", first),
        ("recommendation.assigned", second),
        ("recommendation.status_changed", second),
    ]


async def test_3a_4_deleting_an_account_does_not_deadlock_with_replacing_a_connect_invite(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, database: dict[str, str]
) -> None:
    """The same order in the person's own request: sending a cloud's connect request to an
    address that has an open one revoked it and wrote ``connect_invite.revoked`` (the chain
    lock), then inserted the new request with ``invited_by`` = the person (a foreign key check
    on their row), while their DELETE /v1/me held the row and waited for the chain lock. The
    revocations are now written after the new request's row."""
    other_admin, _ = await _person(client, login)
    tenant = await _workspace(client, other_admin, "Invite Order Ltd")
    headers, me = await _person(client, login)
    _join(owner_sql, tenant, me["id"], "admin")
    box = Outbox()
    set_mailer(box)
    try:
        url = f"/v1/tenants/{tenant}/connect-invites"
        to = f"cloud-admin-{uuid.uuid4().hex[:6]}@example.com"
        sent = await client.post(url, json={"email": to, "provider": "aws"}, headers=headers)
        assert sent.status_code == 201, sent.text

        async def again() -> httpx.Response:
            return await client.post(url, json={"email": to, "provider": "aws"}, headers=headers)

        deleted, replaced = await _race_the_deletion(
            client, database, tenant, headers, me["email"], again
        )
    finally:
        set_mailer(None)

    assert deleted.status_code == 204, deleted.text
    assert replaced.status_code == 201, replaced.text
    assert owner_sql(
        "SELECT action, target_id FROM audit_log WHERE tenant_id = %s "
        "AND action LIKE 'connect_invite.%%' ORDER BY id",
        tenant,
    ) == [
        ("connect_invite.sent", sent.json()["id"]),
        ("connect_invite.revoked", sent.json()["id"]),
        ("connect_invite.sent", replaced.json()["id"]),
    ]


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


SIGN_IN = text(
    "SELECT outcome FROM app_user_sign_in(:id, :sub, :email, NULL, true, :h, :iat, :auth)"
)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)


async def _sign_in_outcome(h: bytes, iat: object, auth: object) -> str:
    """``app_user_sign_in``'s outcome for a token, rolled back (an ``ok`` creates nothing)."""
    sub = f"dev|again-{secrets.token_hex(4)}"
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
                "auth": auth,
            },
        )
        outcome = str(row.scalar_one())
        await trans.rollback()
    return outcome


async def test_3a_4_tokens_are_refused_while_the_sign_in_deletion_is_pending(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """Review of 8ba00d3, item 1: until the provider confirms the sign-in is deleted, a
    session there can still refresh, and a refreshed token's ``iat`` is new (OIDC Core 1.0
    §12.2). So every token for the erased sign-in ID is refused while the outbox row exists,
    whatever its ``iat`` or ``auth_time``. RFC 7519 §4.1.6: ``iat`` is optional; a token with
    neither time counts as issued before."""
    _, me = await _person(client, login)
    digest = secrets.token_bytes(32)
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, user_id=uuid.UUID(me["id"]))
        await s.execute(text("SELECT app_user_erase_self(:h)"), {"h": digest})
    [(deleted_at,)] = owner_sql("SELECT deleted_at FROM app_user WHERE id = %s", me["id"])
    assert len(owner_sql(OUTBOX, me["id"])) == 1  # pending
    pending = [
        (None, None),
        (deleted_at - SECOND, None),
        (deleted_at + 2 * SECOND, None),  # the reviewer's probe: a refresh after the erasure
        (deleted_at + 2 * SECOND, deleted_at - SECOND),
        (deleted_at + 2 * SECOND, deleted_at + SECOND),  # even a session begun after it
    ]
    for iat, auth in pending:
        assert await _sign_in_outcome(digest, iat, auth) == "account_deleted", (iat, auth)
    # Non-vacuous: another sign-in ID is not refused.
    assert await _sign_in_outcome(secrets.token_bytes(32), None, None) == "ok"


async def test_3a_4_after_the_provider_confirms_only_older_sessions_are_refused(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """Review item 1: once the deletion at the provider is confirmed (``sign_in_deleted_at``),
    a token is refused when its session began before that: ``auth_time`` when the token has it
    (WorkOS access tokens do; OIDC Core §12.2 keeps it at the original sign-in on refresh),
    else ``iat``."""
    _, me = await _person(client, login)
    digest = secrets.token_bytes(32)
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, user_id=uuid.UUID(me["id"]))
        outbox = (
            await s.execute(text("SELECT app_user_erase_self(:h)"), {"h": digest})
        ).scalar_one()
    owner_sql("SELECT account_provider_settle(%s, true, NULL)", outbox)
    assert owner_sql(OUTBOX, me["id"]) == []
    [(confirmed,)] = owner_sql("SELECT sign_in_deleted_at FROM app_user WHERE id = %s", me["id"])
    assert confirmed is not None
    later = confirmed + 6 * MINUTE  # past the 5-minute clock-skew margin (next test)
    cases = [
        (None, None, "account_deleted"),
        (confirmed - SECOND, None, "account_deleted"),
        (later, confirmed - SECOND, "account_deleted"),  # refreshed old session
        (confirmed - SECOND, later, "ok"),  # auth_time wins over iat
        (None, later, "ok"),
        (later, None, "ok"),
        (later + SECOND, later, "ok"),
    ]
    for iat, auth, expected in cases:
        assert await _sign_in_outcome(digest, iat, auth) == expected, (iat, auth)


async def test_3a_4_a_session_begun_just_after_the_confirmation_is_refused_for_clock_skew(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """Re-verify of b483961, nit 1: the provider's clock and ours may differ, so a token whose
    ``iat`` (or ``auth_time``) is just after the confirmation may come from a session begun
    before it. Within 5 minutes after ``sign_in_deleted_at`` (``clock_skew`` in
    ``app_user_sign_in``, ADR-027 §4) the token is refused; after that it may start a new
    account."""
    _, me = await _person(client, login)
    digest = secrets.token_bytes(32)
    async with get_sessionmaker()() as s, s.begin():
        await scope(s, user_id=uuid.UUID(me["id"]))
        outbox = (
            await s.execute(text("SELECT app_user_erase_self(:h)"), {"h": digest})
        ).scalar_one()
    owner_sql("SELECT account_provider_settle(%s, true, NULL)", outbox)
    [(confirmed,)] = owner_sql("SELECT sign_in_deleted_at FROM app_user WHERE id = %s", me["id"])
    cases = [
        (confirmed + MINUTE, None, "account_deleted"),  # the reviewer's probe
        (None, confirmed + MINUTE, "account_deleted"),
        (confirmed + 6 * MINUTE, confirmed + MINUTE, "account_deleted"),  # auth_time decides
        (confirmed + 5 * MINUTE - SECOND, None, "account_deleted"),
        (confirmed + 5 * MINUTE, None, "ok"),
        (confirmed + 6 * MINUTE, None, "ok"),
        (None, confirmed + 6 * MINUTE, "ok"),
    ]
    for iat, auth, expected in cases:
        assert await _sign_in_outcome(digest, iat, auth) == expected, (iat, auth)


async def test_3a_4_a_refreshed_token_does_not_recreate_the_account(  # type: ignore[no-untyped-def]
    client: AsyncClient, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's probe through the API: after ``DELETE /v1/me`` a WorkOS session that
    refreshes (new ``iat``, same ``auth_time``) gets ``401 account_deleted``, and no account
    with the person's email or name comes back."""
    import time

    import test_workos_auth as workos_tokens

    from cloudoptics.identity import auth

    sub = f"user_01{uuid.uuid4().hex[:12].upper()}"
    email = f"refresh-{uuid.uuid4().hex[:6]}@example.com"
    name = f"Ada{uuid.uuid4().hex[:6]}"

    def profile(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"id": sub, "email": email, "email_verified": True, "first_name": name}
        )

    verifier = workos_tokens.verifier(profile)
    settings = get_settings()
    saved = settings.model_dump()
    signed_in = int(time.time()) - 600  # a session begun 10 minutes ago
    try:
        settings.auth_mode = "oidc"
        settings.workos_client_id = workos_tokens.CLIENT_ID
        settings.workos_api_key = "sk_test_key"
        monkeypatch.setattr(auth, "get_verifier", lambda: verifier)
        first = workos_tokens.token(sub=sub, iat=signed_in, auth_time=signed_in)
        old = {"Authorization": "Bearer " + first}
        me = (await client.get("/v1/me", headers=old)).json()
        assert me["email"] == email
        assert (await _delete(client, old, email)).status_code == 204
        [(deleted_at,)] = owner_sql("SELECT deleted_at FROM app_user WHERE id = %s", me["id"])

        await asyncio.sleep(1.1)  # PyJWT refuses an iat in the future; wait for a later one
        for claims in ({"auth_time": signed_in}, {}):
            iat = int(time.time())
            assert iat > deleted_at.timestamp()  # type: ignore[attr-defined]
            refreshed = workos_tokens.token(sub=sub, iat=iat, **claims)
            r = await client.get("/v1/me", headers={"Authorization": "Bearer " + refreshed})
            assert r.status_code == 401 and r.json()["code"] == "account_deleted", claims
        assert owner_sql("SELECT count(*) FROM app_user WHERE email = %s", email) == [(0,)]
        assert owner_sql("SELECT count(*) FROM app_user WHERE display_name = %s", name) == [(0,)]

        # WorkOS confirms the deletion. The old session, refreshed again, is still refused
        # through its auth_time; a session begun after the confirmation is a new account.
        [(outbox_id, _, _)] = owner_sql(OUTBOX, me["id"])
        owner_sql("SELECT account_provider_settle(%s, true, NULL)", outbox_id)
        # Confirmed 6 minutes ago, so a session begun now is past the clock-skew margin.
        owner_sql(
            "UPDATE app_user SET sign_in_deleted_at = sign_in_deleted_at - interval '6 minutes' "
            "WHERE id = %s",
            me["id"],
        )
        await asyncio.sleep(1.1)
        now = int(time.time())
        refreshed = workos_tokens.token(sub=sub, iat=now, auth_time=signed_in)
        r = await client.get("/v1/me", headers={"Authorization": "Bearer " + refreshed})
        assert r.status_code == 401 and r.json()["code"] == "account_deleted"
        fresh = workos_tokens.token(sub=sub, iat=now, auth_time=now)
        again = (await client.get("/v1/me", headers={"Authorization": "Bearer " + fresh})).json()
        assert again["email"] == email and again["id"] != me["id"]
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)


def test_3a_4_a_sign_in_racing_the_erasure_does_not_recreate_the_account(
    database: dict[str, str],
) -> None:
    """Found while checking the review of PR #200 (0f555be): a sign-in that passed the
    tombstone check just before the erasure committed waited for the erasure's row lock and
    then, the sign-in ID gone from the row, inserted a new account with the person's email and
    name that no token could use again. A changed sign-in now waits for the row first and checks
    the tombstone again; an unchanged one (even a day-old one) neither waits nor writes."""
    import hashlib
    import threading

    app_url = database["app"].replace("postgresql+psycopg://", "postgresql://", 1)
    owner_url = database["owner"].replace("postgresql+psycopg://", "postgresql://", 1)
    call = (
        "SELECT id, outcome, created FROM app_user_sign_in(%s, %s, %s, %s, true, %s, now(), now())"
    )

    def sign_in(args: tuple[object, ...], seen: dict[str, object]) -> None:
        with psycopg.connect(app_url, autocommit=True) as conn:
            seen["row"] = conn.execute(call, args).fetchone()

    for name, day_old in (("Ada Lovelace", False), ("Ada", True)):
        sub = f"dev|race-{uuid.uuid4().hex[:8]}"
        email = f"race-{uuid.uuid4().hex[:8]}@example.com"
        h = hashlib.sha256(sub.encode()).digest()
        with psycopg.connect(app_url, autocommit=True) as conn:
            created = conn.execute(call, (uuid.uuid4(), sub, email, "Ada", h)).fetchone()
        assert created is not None
        user_id = created[0]
        with psycopg.connect(owner_url) as erase:
            if day_old:
                erase.execute(
                    "UPDATE app_user SET last_seen_at = now() - interval '2 days' WHERE id = %s",
                    (user_id,),
                )
                erase.commit()
            erase.execute("SELECT app_user_tombstone(%s, %s)", (user_id, h))
            seen: dict[str, object] = {}
            racer = threading.Thread(
                target=sign_in, args=((uuid.uuid4(), sub, email, name, h), seen)
            )
            racer.start()
            racer.join(1.0)
            seen["waited"] = racer.is_alive()
            erase.commit()
            racer.join(10)
        with psycopg.connect(owner_url, autocommit=True) as owner:
            again = owner.execute(
                "SELECT count(*) FROM app_user WHERE auth_subject = %s OR email = %s", (sub, email)
            ).fetchone()
        assert again == (0,), name  # nothing recreated: no row holds the sign-in ID or email
        if day_old:  # 0081's read path: answers from the row as it was, writes nothing
            assert seen == {"row": (user_id, "ok", False), "waited": False}
        else:
            assert seen == {"row": (None, "account_deleted", False), "waited": True}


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
    due_now = "UPDATE account_provider_outbox SET next_attempt_at = now() WHERE id = %s"
    for expected in ("returned 500", "failed: ConnectError"):
        with pytest.raises(ProviderError):
            await account.delete_sign_in(outbox_id)
        [(attempts, error, wait)] = owner_sql(
            "SELECT attempts, last_error, next_attempt_at - now() FROM account_provider_outbox "
            "WHERE id = %s",
            outbox_id,
        )
        assert expected in str(error)
        assert "sk_test" not in str(error)
        # Review item 7: a try before the backoff ends takes nothing and calls no one.
        calls = len(workos_api.seen)
        assert await account.delete_sign_in(outbox_id) is None
        assert len(workos_api.seen) == calls
        owner_sql(due_now, outbox_id)  # the backoff has passed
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


async def test_3a_4_an_owner_step_waits_for_an_owner_and_is_not_settled(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql, workos_api: FakeWorkOS
) -> None:
    """Review item 2: without the WorkOS API the job cannot delete the sign-in. The outbox
    row is the only record of which provider user to delete (the tombstone overwrote the
    sign-in ID), so it stays, marked ``owner_step``, with its next try a week out; the
    account's tokens stay refused. An owner removes the sign-in by hand, then confirms with
    ``account.confirm_sign_in_removed`` (``python -m cloudoptics.identity.account_cli``)."""
    me, outbox_id = await _deleted(client, login, owner_sql)
    settings = get_settings()
    settings.auth_mode = "oidc"
    settings.workos_api_key = ""
    assert await account.delete_sign_in(outbox_id) == "owner_step"
    [(subject, attempts, error, wait)] = owner_sql(
        "SELECT subject, attempts, last_error, next_attempt_at - now() "
        "FROM account_provider_outbox WHERE id = %s",
        outbox_id,
    )
    assert (subject, attempts, error) == (WORKOS_SUBJECT, 1, "owner_step")
    assert timedelta(days=6, hours=23) < wait <= timedelta(days=7)  # type: ignore[operator]
    assert outbox_id not in await account.due_sign_in_deletions()
    assert workos_api.seen == []
    sign_in_deleted = (
        "SELECT action, actor_type, after FROM audit_log "
        "WHERE action = 'account.sign_in_deleted' AND target_id = %s"
    )
    assert owner_sql(sign_in_deleted, me["id"]) == []
    assert owner_sql("SELECT sign_in_deleted_at FROM app_user WHERE id = %s", me["id"]) == [(None,)]

    assert await account.confirm_sign_in_removed(outbox_id) == uuid.UUID(me["id"])
    assert owner_sql(OUTBOX, me["id"]) == []
    [(confirmed,)] = owner_sql("SELECT sign_in_deleted_at FROM app_user WHERE id = %s", me["id"])
    assert confirmed is not None
    assert owner_sql(sign_in_deleted, me["id"]) == [
        ("account.sign_in_deleted", "staff", {"signIn": "owner_step"})
    ]
    assert await account.confirm_sign_in_removed(outbox_id) is None  # once
    assert len(owner_sql(sign_in_deleted, me["id"])) == 1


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
    # One try per job: the claim respects the outbox's backoff, so a Procrastinate retry
    # seconds later would find nothing; the sweep queues the next try once the row is due.
    assert privacy_jobs.sign_in_delete.retry_strategy is None


async def test_3a_4_queueing_a_sign_in_deletion_goes_through_defer_task(app) -> None:  # type: ignore[no-untyped-def]
    """ADR-029 §7: every job is queued through ``jobs.defer_task``, so a job pool that stays
    full is ``JobQueueBusyError`` (503), not procrastinate's wrapped pool error (500)."""
    from cloudoptics.platform import jobs

    connector = procrastinate.PsycopgConnector(
        conninfo=jobs._conninfo(get_settings().app_database_url),
        min_size=0,
        max_size=1,
        timeout=0.2,
    )
    bare = procrastinate.App(connector=connector)
    async with bare.open_async(), connector.pool.connection(timeout=30):
        with pytest.raises(jobs.JobQueueBusyError):
            await account.defer_sign_in_deletion(bare, uuid.uuid4())


async def test_3a_4_the_deletion_stands_when_its_job_cannot_be_queued(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql: Sql,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DELETE /v1/me queues the job inside its transaction, before the commit: a full queue
    must not turn the erasure into an error (nor roll it back). The outbox row stays due, and
    the sweep queues it within 10 minutes."""
    from cloudoptics.platform import jobs

    tried: list[uuid.UUID] = []

    async def busy(app: object, oid: uuid.UUID, delay: int = 0) -> None:
        tried.append(oid)
        raise jobs.JobQueueBusyError

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(account, "defer_sign_in_deletion", busy)
    _, me = await _person(client, login)
    headers = await login(me["email"])
    with caplog.at_level("WARNING", logger=account.__name__):
        assert (await _delete(client, headers, me["email"])).status_code == 204
    [(outbox_id, _, attempts)] = owner_sql(OUTBOX, me["id"])
    assert tried == [outbox_id] and attempts == 0
    assert outbox_id in await account.due_sign_in_deletions()  # what the sweep queues
    [message] = [r.getMessage() for r in caplog.records if r.name == account.__name__]
    assert message == f"sign-in deletion {outbox_id} not queued (JobQueueBusyError); the sweep will"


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
    # Review item 4: "the invitations sent to you" includes the cloud-connect invitations
    # ("Send to my cloud admin", ADR-022) addressed to the person's email.
    connect_invites = "SELECT count(*) FROM connect_invite WHERE email = %s"
    for t, email in ((tenant, guest), (other, guest.upper()), (tenant, stranger)):
        owner_sql(
            "INSERT INTO connect_invite (id, tenant_id, provider, email, token_hash, expires_at) "
            "VALUES (%s, %s, 'aws', %s, %s, now() + interval '7 days')",
            uuid.uuid4(),
            t,
            email,
            secrets.token_bytes(32),
        )
    assert owner_sql(connect_invites, guest) == [(2,)]

    assert (await _delete(client, guest_headers, guest)).status_code == 204

    assert owner_sql(invites, guest) == [(0,)]
    assert owner_sql("SELECT count(*) FROM invite WHERE accepted_by = %s", me["id"]) == [(0,)]
    assert owner_sql(invites, stranger) == [(1,)]
    assert owner_sql(connect_invites, guest) == [(0,)]
    assert owner_sql(connect_invites, stranger) == [(1,)]
    # The deletion's own audit entries keep no IP address or browser (review item 4).
    written = owner_sql(
        "SELECT action, ip, user_agent FROM audit_log WHERE target_id = %s "
        "AND action IN ('account.deleted', 'member.left') ORDER BY id",
        me["id"],
    )
    assert written == [("member.left", None, None), ("account.deleted", None, None)]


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


async def test_3a_4_staff_erase_an_account_at_a_verified_request(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql: Sql
) -> None:
    """docs/11g RB-14, review item 5: the runbook's step for a person who cannot sign in. It
    refuses while a membership remains, erases like ``DELETE /v1/me`` (the old sign-in's
    tokens are refused), and prints ids only."""
    from cloudoptics.identity import account_cli

    headers, me = await _person(client, login)
    user = uuid.UUID(me["id"])
    await _workspace(client, headers, "Request Ltd")
    code, message = await account_cli._run("erase", user)
    assert code == 1 and "still belongs to a workspace" in message
    owner_sql("DELETE FROM membership WHERE user_id = %s", me["id"])

    code, message = await account_cli._run("erase", user)
    [(outbox_id, subject, _)] = owner_sql(OUTBOX, me["id"])
    assert code == 0 and str(outbox_id) in message
    assert me["email"] not in message and str(subject) not in message
    assert owner_sql(ACCOUNT, me["id"])[0][0] == f"deleted+{me['id']}@deleted.invalid"
    [entry] = owner_sql(
        "SELECT actor_type, actor_id, ip, after FROM audit_log "
        "WHERE action = 'account.deleted' AND target_id = %s",
        me["id"],
    )
    assert entry == ("staff", None, None, {"reason": "staff_request", "signIn": "queued"})
    r = await client.get("/v1/me", headers=headers)
    assert r.status_code == 401 and r.json()["code"] == "account_deleted"
    assert await account_cli._run("erase", user) == (1, f"{user}: no live account with this id")

    code, message = await account_cli._run("sign-in-removed", outbox_id)  # type: ignore[arg-type]
    assert code == 0 and me["id"] in message
    assert owner_sql(OUTBOX, me["id"]) == []
    assert (await account_cli._run("sign-in-removed", outbox_id))[0] == 1  # type: ignore[arg-type]


def test_3a_4_the_staff_command_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cloudoptics.identity import account_cli

    seen: list[tuple[str, uuid.UUID]] = []

    async def run(command: str, target: uuid.UUID) -> tuple[int, str]:
        seen.append((command, target))
        return (0, "done") if command == "erase" else (1, "nothing")

    monkeypatch.setattr(account_cli, "_run", run)
    target = uuid.uuid4()
    assert account_cli.main(["erase", str(target)]) == 0
    assert account_cli.main(["sign-in-removed", str(target)]) == 1
    assert seen == [("erase", target), ("sign-in-removed", target)]
    out = capsys.readouterr()
    assert (out.out, out.err) == ("done\n", "nothing\n")
    with pytest.raises(SystemExit):
        account_cli.main(["purge", str(target)])
    with pytest.raises(SystemExit):
        account_cli.main(["erase", "not-a-uuid"])
