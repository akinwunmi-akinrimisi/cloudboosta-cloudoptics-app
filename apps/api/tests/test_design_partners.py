"""Design partners for Cloudoptics staff (PRD v2 stage 3c; ADR-034; migration 0087).

``/v1/admin/partners``: staff with MFA only. Staff put a workspace in the design-partner
programme, see its activation (the funnel's first-time steps), the "connected AWS within 15
minutes" exit-gate measure (from the sign-up of the workspace's first member who is not staff to
its first successful AWS validation) and its actions (audit rows its people wrote, never staff's),
each with the ids of the rows behind it, and record, edit and see its answers to the six questions
with who recorded each (a user id, shown as the email at read time) and when. Answers are
capped, never logged, never copied into the audit log, readable only in the staff scope, and go
with the workspace. Every read and write is in the workspace's audit log and the platform's.

The test database is shared by the session: the list tests start from an empty programme
(other files seed ``design_partner`` rows through ``test_data_deletion.seed_workspace``).
"""

from __future__ import annotations

import json
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from conftest import ADMIN_URL, API_DIR, _with_db
from httpx import AsyncClient
from sqlalchemy import text
from test_analytics import staff_email  # noqa: F401 - pytest fixture
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_cross_tenant import as_app  # noqa: F401 - pytest fixture
from test_drift_migration import plain_owner

from cloudoptics.analytics.partner_questions import ANSWER_MAX_CHARS, QUESTIONS
from cloudoptics.identity.deps import CurrentUser, Session, User

BASE = "/v1/admin/partners"
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def workspace(client: AsyncClient, login, name: str = "Partner") -> tuple[str, dict]:  # type: ignore[no-untyped-def]
    headers = await login()
    r = await client.post("/v1/tenants", json={"name": name, "countryCode": "NG"}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"], headers


async def user_id(client: AsyncClient, headers: dict[str, str]) -> str:
    r = await client.get("/v1/me", headers=headers)
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def first_member(owner_sql, tenant: str) -> str:  # type: ignore[no-untyped-def]
    """The workspace's first member (who made it)."""
    rows = owner_sql(
        "SELECT user_id::text FROM membership WHERE tenant_id = %s ORDER BY created_at, user_id "
        "LIMIT 1",
        tenant,
    )
    return str(rows[0][0])  # type: ignore[index]


def signed_up(owner_sql, user: str, when: datetime) -> str:  # type: ignore[no-untyped-def]
    """Set when the user signed up (``app_user.created_at``); the user's id."""
    owner_sql("UPDATE app_user SET created_at = %s WHERE id = %s", when, user)
    return user


def join(owner_sql, tenant: str, user: str, role: str = "admin") -> None:  # type: ignore[no-untyped-def]
    owner_sql(
        "INSERT INTO membership (tenant_id, user_id, role) VALUES (%s, %s, %s)", tenant, user, role
    )


def at_step(owner_sql, tenant: str, event: str, when: datetime | None) -> int | None:  # type: ignore[no-untyped-def]
    """Set (or, with None, remove) the workspace's funnel row for one step; its id."""
    owner_sql("DELETE FROM funnel_event WHERE tenant_id = %s AND event = %s", tenant, event)
    if when is None:
        return None
    rows = owner_sql(
        "INSERT INTO funnel_event (event, tenant_id, occurred_at) VALUES (%s, %s, %s) RETURNING id",
        event,
        tenant,
        when,
    )
    return int(rows[0][0])  # type: ignore[call-overload]


async def aws_connection(  # type: ignore[no-untyped-def]
    client: AsyncClient, owner_sql, tenant: str, headers: dict[str, str], status: str
) -> str:
    """An AWS connection made through the API, then set to ``status`` as a validation would."""
    account = "".join(secrets.choice("0123456789") for _ in range(12))
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    assert r.status_code in (200, 201), r.text
    conn = str(r.json()["connection"]["id"])
    owner_sql("UPDATE cloud_connection SET status = %s WHERE id = %s", status, conn)
    owner_sql("DELETE FROM sync_run WHERE connection_id = %s", conn)
    return conn


def validated(  # type: ignore[no-untyped-def]
    owner_sql, tenant: str, connection: str, at: datetime, status: str = "succeeded"
) -> str:
    """A validation run of the connection, finished at ``at``, as ``run_validation`` writes it."""
    run = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO sync_run (id, tenant_id, connection_id, job_type, status, started_at, "
        "finished_at) VALUES (%s, %s, %s, 'connection.validate', %s, %s, %s)",
        run,
        tenant,
        connection,
        status,
        at - timedelta(seconds=5),
        at,
    )
    return run


def audit_row(  # type: ignore[no-untyped-def]
    owner_sql,
    tenant: str,
    action: str,
    actor: str = "user",
    target: str | None = None,
    after: dict[str, Any] | None = None,
    actor_id: str | None = None,
) -> int:
    """An audit row as the app writes it (the chain's hashes are not what is tested here)."""
    rows = owner_sql(
        "INSERT INTO audit_log (tenant_id, actor_type, actor_id, action, target_type, target_id, "
        "after, row_hash) VALUES (%s, %s, %s, %s, 't', %s, CAST(%s AS jsonb), %s) RETURNING id",
        tenant,
        actor,
        actor_id or uuid.uuid4(),
        action,
        target,
        json.dumps(after) if after is not None else None,
        secrets.token_bytes(32),
    )
    return int(rows[0][0])  # type: ignore[call-overload]


async def staff_headers(login, email: str) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return await login(email, mfa=True)  # type: ignore[no-any-return]


async def add(client: AsyncClient, staff: dict[str, str], tenant: str) -> dict[str, Any]:
    r = await client.post(BASE, json={"workspaceId": tenant}, headers=staff)
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def empty_programme(owner_sql) -> None:  # type: ignore[no-untyped-def]
    owner_sql("DELETE FROM design_partner")


def staff_audit(owner_sql, tenant: str | None, action: str) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    """The ``after`` of each staff audit row with this action, in the workspace's chain (or, with
    None, the platform's rows about any workspace)."""
    if tenant is None:
        rows = owner_sql(
            "SELECT after FROM audit_log WHERE tenant_id IS NULL AND action = %s ORDER BY id",
            action,
        )
    else:
        rows = owner_sql(
            "SELECT after FROM audit_log WHERE tenant_id = %s AND action = %s "
            "AND actor_type = 'staff' ORDER BY id",
            tenant,
            action,
        )
    return [r[0] for r in rows]  # type: ignore[misc]


# --- Access ---------------------------------------------------------------------------------


async def test_partner_routes_are_for_staff_with_mfa_only(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    tenant, member = await workspace(client, login)
    routes = [
        ("GET", BASE, None),
        ("POST", BASE, {"workspaceId": tenant}),
        ("GET", f"{BASE}/{tenant}", None),
        ("DELETE", f"{BASE}/{tenant}", None),
        ("PUT", f"{BASE}/{tenant}/answers/1", {"answer": "x"}),
        ("DELETE", f"{BASE}/{tenant}/answers/1", None),
    ]
    for method, path, body in routes:
        # The workspace's own admin is not staff.
        r = await client.request(method, path, json=body, headers=member)
        assert r.status_code == 403, (method, path, r.status_code)
        r = await client.request(method, path, json=body, headers=await login(mfa=True))
        assert r.status_code == 403, (method, path)
        r = await client.request(method, path, json=body, headers=await login(staff_email))
        assert r.status_code == 401 and r.json()["code"] == "mfa_required", (method, path)
        assert (await client.request(method, path, json=body)).status_code == 401
    assert owner_sql("SELECT count(*) FROM design_partner WHERE tenant_id = %s", tenant) == [(0,)]


# Whether the staff analytics scope is on (module-level SQL; nothing is formatted into it).
ANALYTICS_SETTING = text("SELECT current_setting('app.analytics_read', true)")


async def test_the_routes_open_the_staff_scope_themselves(  # type: ignore[no-untyped-def]
    app,
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    """Review of #226 round 2 (N2): the routes open the staff analytics scope themselves
    (``partner_staff``), whatever the shared staff check does. With a check in its place that
    opens no scope, staff still list partners and record and read answers."""
    from cloudoptics.analytics import partners

    scope_seen: list[str | None] = []

    async def checks_and_opens_nothing(user: User, session: Session) -> CurrentUser:
        scope_seen.append((await session.execute(ANALYTICS_SETTING)).scalar())
        return user

    staff = await staff_headers(login, staff_email)
    tenant, _ = await workspace(client, login)
    app.dependency_overrides[partners.STAFF_DEPENDENCY] = checks_and_opens_nothing
    try:
        await add(client, staff, tenant)
        r = await client.put(f"{BASE}/{tenant}/answers/2", json={"answer": "x"}, headers=staff)
        assert r.status_code == 200, r.text
        r = await client.get(f"{BASE}/{tenant}", headers=staff)
        assert r.status_code == 200, r.text
        assert r.json()["answers"][1]["answer"] == "x"
        r = await client.get(BASE, headers=staff)
        assert r.status_code == 200, r.text
        assert tenant in {p["workspaceId"] for p in r.json()["partners"]}
    finally:
        app.dependency_overrides.pop(partners.STAFF_DEPENDENCY, None)
    # The stand-in ran on every request, and no scope was open when it did.
    assert len(scope_seen) == 4 and set(scope_seen) <= {None, ""}


# --- The six questions ----------------------------------------------------------------------


async def test_3c_2_staff_record_edit_and_see_the_six_answers(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    tenant, _ = await workspace(client, login, "Answers Ltd")
    staff = await staff_headers(login, staff_email)
    added = await add(client, staff, tenant)
    assert added["workspaceName"] == "Answers Ltd" and added["addedByEmail"] == staff_email
    assert added["answered"] == 0

    r = await client.get(f"{BASE}/{tenant}", headers=staff)
    assert r.status_code == 200, r.text
    answers = r.json()["answers"]
    # The six questions, numbered 1 to 6, word for word from the canonical list.
    assert [(a["question"], a["wording"]) for a in answers] == sorted(QUESTIONS.items())
    assert all(a["answer"] is None and a["recordedByEmail"] is None for a in answers)

    r = await client.put(
        f"{BASE}/{tenant}/answers/1", json={"answer": "  About N1,650.  "}, headers=staff
    )
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["question"] == 1 and first["wording"] == QUESTIONS[1]
    assert first["answer"] == "About N1,650."
    assert first["recordedByEmail"] == staff_email and first["recordedAt"]

    # Another staff member edits it: the answer and who recorded it change.
    other = f"growth-{secrets.token_hex(3)}@cloudoptics.example"
    from cloudoptics.platform.settings import get_settings

    get_settings().platform_admin_emails = f"{staff_email},{other}"
    second_staff = await staff_headers(login, other)
    r = await client.put(
        f"{BASE}/{tenant}/answers/1", json={"answer": "Line one\r\nline two"}, headers=second_staff
    )
    assert r.status_code == 200, r.text
    edited = r.json()
    assert edited["answer"] == "Line one\nline two" and edited["recordedByEmail"] == other
    assert edited["recordedAt"] >= first["recordedAt"]
    await client.put(
        f"{BASE}/{tenant}/answers/6", json={"answer": "N50,000, by transfer"}, headers=staff
    )

    detail = (await client.get(f"{BASE}/{tenant}", headers=staff)).json()
    by_number = {a["question"]: a for a in detail["answers"]}
    assert by_number[1]["answer"] == "Line one\nline two"
    assert by_number[6]["answer"] == "N50,000, by transfer"
    assert detail["answered"] == 2
    # Stored by number, never by wording.
    assert owner_sql(
        "SELECT question FROM design_partner_answer WHERE tenant_id = %s ORDER BY 1", tenant
    ) == [(1,), (6,)]

    # Who recorded each is stored as the staff member's user id, never a copy of the email: the
    # email shown is read from their account each time.
    staff_id, other_id = await user_id(client, staff), await user_id(client, second_staff)
    assert owner_sql("SELECT added_by::text FROM design_partner WHERE tenant_id = %s", tenant) == [
        (staff_id,)
    ]
    assert owner_sql(
        "SELECT question, recorded_by::text FROM design_partner_answer WHERE tenant_id = %s "
        "ORDER BY 1",
        tenant,
    ) == [(1, other_id), (6, staff_id)]
    assert (
        owner_sql(
            "SELECT column_name FROM information_schema.columns WHERE table_name IN "
            "('design_partner', 'design_partner_answer') AND column_name LIKE '%%email%%'"
        )
        == []
    )
    # A staff member whose account is gone: the answer stays, recorded by "former staff" (no
    # email: the web says so).
    owner_sql("DELETE FROM app_user WHERE id = %s", other_id)
    detail = (await client.get(f"{BASE}/{tenant}", headers=staff)).json()
    by_number = {a["question"]: a for a in detail["answers"]}
    assert by_number[1]["answer"] == "Line one\nline two"
    assert by_number[1]["recordedByEmail"] is None and by_number[1]["recordedAt"]
    assert by_number[6]["recordedByEmail"] == staff_email
    assert detail["addedByEmail"] == staff_email

    r = await client.delete(f"{BASE}/{tenant}/answers/1", headers=staff)
    assert r.status_code == 204
    detail = (await client.get(f"{BASE}/{tenant}", headers=staff)).json()
    assert {a["question"]: a["answer"] for a in detail["answers"]}[1] is None
    assert detail["answered"] == 1


@pytest.mark.parametrize("question", [0, 7, -1])
async def test_only_questions_one_to_six(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    staff_email: str,  # noqa: F811
    question: int,
) -> None:
    tenant, _ = await workspace(client, login)
    staff = await staff_headers(login, staff_email)
    await add(client, staff, tenant)
    r = await client.put(f"{BASE}/{tenant}/answers/{question}", json={"answer": "x"}, headers=staff)
    assert r.status_code == 422


async def test_3c_2_answers_are_capped_and_never_logged_or_audited(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    tenant, _ = await workspace(client, login)
    staff = await staff_headers(login, staff_email)
    await add(client, staff, tenant)
    marker = f"secret-{secrets.token_hex(6)}"
    path = f"{BASE}/{tenant}/answers/3"

    too_long = marker + "x" * (ANSWER_MAX_CHARS + 1 - len(marker))
    r = await client.put(path, json={"answer": too_long}, headers=staff)
    assert r.status_code == 422
    assert marker not in r.text
    for blank in ("", "   ", "\x00\x01"):
        r = await client.put(path, json={"answer": blank}, headers=staff)
        assert r.status_code == 422, repr(blank)
    longest = marker + "y" * (ANSWER_MAX_CHARS - len(marker))
    r = await client.put(path, json={"answer": longest}, headers=staff)
    assert r.status_code == 200, r.text
    assert len(r.json()["answer"]) == ANSWER_MAX_CHARS
    # Control characters (bar tabs and new lines) are dropped, never stored.
    r = await client.put(path, json={"answer": f"{marker}\x00\tok\x1b"}, headers=staff)
    assert r.json()["answer"] == f"{marker}\tok"
    r = await client.get(f"{BASE}/{tenant}", headers=staff)
    assert marker in r.text  # staff see it...

    # ...but no log line and no audit row (either chain) carries it.
    assert marker not in caplog.text
    audits = owner_sql(
        "SELECT action, before::text, after::text FROM audit_log "
        "WHERE (tenant_id = %s OR tenant_id IS NULL) AND action LIKE 'partner.%%'",
        tenant,
    )
    assert audits
    assert not [a for a in audits if marker in str(a)]
    recorded = staff_audit(owner_sql, tenant, "partner.answer_recorded")
    assert recorded == [{"question": 3}, {"question": 3}]

    # Lone surrogates (JSON can carry them) are not text and cannot be stored: refused.
    raw = {**staff, "content-type": "application/json"}
    for body in (b'{"answer": "\\ud800"}', b'{"answer": "ok\\udfff"}'):
        r = await client.put(path, content=body, headers=raw)
        assert r.status_code == 422 and "udfff" not in r.text.lower()
    assert owner_sql(
        "SELECT answer FROM design_partner_answer WHERE tenant_id = %s AND question = 3", tenant
    ) == [(f"{marker}\tok",)]


async def test_3c_2_answers_go_with_the_partner_and_the_workspace(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    staff = await staff_headers(login, staff_email)
    left, _ = await workspace(client, login)
    await add(client, staff, left)
    await client.put(
        f"{BASE}/{left}/answers/2", json={"answer": "Credits end in March"}, headers=staff
    )
    r = await client.delete(f"{BASE}/{left}", headers=staff)
    assert r.status_code == 204
    assert owner_sql("SELECT count(*) FROM design_partner_answer WHERE tenant_id = %s", left) == [
        (0,)
    ]
    assert staff_audit(owner_sql, left, "partner.removed") == [{"answersDeleted": 1}]
    assert (await client.get(f"{BASE}/{left}", headers=staff)).status_code == 404

    gone, _ = await workspace(client, login)
    await add(client, staff, gone)
    await client.put(f"{BASE}/{gone}/answers/4", json={"answer": "Yes"}, headers=staff)
    owner_sql("DELETE FROM tenant WHERE id = %s", gone)
    assert owner_sql("SELECT count(*) FROM design_partner WHERE tenant_id = %s", gone) == [(0,)]
    assert owner_sql("SELECT count(*) FROM design_partner_answer WHERE tenant_id = %s", gone) == [
        (0,)
    ]


async def test_adding_and_unknown_workspaces(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    staff = await staff_headers(login, staff_email)
    nowhere = str(uuid.uuid4())
    r = await client.post(BASE, json={"workspaceId": nowhere}, headers=staff)
    assert r.status_code == 404
    assert owner_sql("SELECT count(*) FROM design_partner WHERE tenant_id = %s", nowhere) == [(0,)]
    tenant, _ = await workspace(client, login)
    await add(client, staff, tenant)
    r = await client.post(BASE, json={"workspaceId": tenant}, headers=staff)
    assert r.status_code == 409
    # A workspace that is not a partner has no page and takes no answers.
    other, _ = await workspace(client, login)
    for method, path in (
        ("GET", f"{BASE}/{other}"),
        ("DELETE", f"{BASE}/{other}"),
        ("PUT", f"{BASE}/{other}/answers/1"),
        ("DELETE", f"{BASE}/{other}/answers/1"),
    ):
        r = await client.request(method, path, json={"answer": "x"}, headers=staff)
        assert r.status_code == 404, (method, path)
    assert owner_sql("SELECT count(*) FROM design_partner_answer WHERE tenant_id = %s", other) == [
        (0,)
    ]
    assert staff_audit(owner_sql, tenant, "partner.added") == [{}]
    platform = staff_audit(owner_sql, None, "partner.added")
    assert {"tenantId": tenant} in platform


async def test_answers_and_lists_are_not_cached(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    staff_email: str,  # noqa: F811
) -> None:
    """OWASP ASVS 4.0.3 8.2.1: no browser or proxy keeps a copy of what staff read."""
    staff = await staff_headers(login, staff_email)
    tenant, _ = await workspace(client, login)
    responses = [
        await client.post(BASE, json={"workspaceId": tenant}, headers=staff),
        await client.get(BASE, headers=staff),
        await client.get(f"{BASE}/{tenant}", headers=staff),
        await client.put(f"{BASE}/{tenant}/answers/5", json={"answer": "No"}, headers=staff),
        await client.delete(f"{BASE}/{tenant}/answers/5", headers=staff),
    ]
    assert [r.status_code for r in responses] == [201, 200, 200, 200, 204]
    assert {r.headers.get("cache-control") for r in responses} == {"no-store"}


async def test_r226_member_and_viewer_get_403(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    """Review of #226: the workspace's own members and viewers, with MFA, read nothing."""
    tenant, _ = await workspace(client, login)
    staff = await staff_headers(login, staff_email)
    await add(client, staff, tenant)
    await client.put(f"{BASE}/{tenant}/answers/1", json={"answer": "hidden"}, headers=staff)
    for role in ("member", "viewer"):
        headers = await login(f"{role}-{secrets.token_hex(3)}@example.com", mfa=True)
        join(owner_sql, tenant, await user_id(client, headers), role)
        for method, path, body in (
            ("GET", BASE, None),
            ("GET", f"{BASE}/{tenant}", None),
            ("PUT", f"{BASE}/{tenant}/answers/1", {"answer": "x"}),
            ("DELETE", f"{BASE}/{tenant}", None),
        ):
            r = await client.request(method, path, json=body, headers=headers)
            assert r.status_code == 403, (role, method, path)
            assert "hidden" not in r.text


async def test_r226_failed_save_never_logs_answer(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of #226: force the INSERT to fail (question 9 breaks the CHECK). PostgreSQL's
    error then carries the failing row, answer included ("DETAIL: Failing row contains"): the
    route logs the error's type and the ids only, and answers 500 without it."""
    from sqlalchemy import text

    from cloudoptics.analytics import partners

    caplog.set_level(logging.DEBUG)
    tenant, _ = await workspace(client, login)
    staff = await staff_headers(login, staff_email)
    await add(client, staff, tenant)
    monkeypatch.setattr(
        partners,
        "SAVE_ANSWER",
        text(
            "INSERT INTO design_partner_answer (tenant_id, question, answer, recorded_by) "
            "VALUES (:t, 9 + 0 * :q, :a, :u) RETURNING question, answer, recorded_at"
        ),
    )
    marker = f"failsecret-{secrets.token_hex(4)}"
    r = await client.put(f"{BASE}/{tenant}/answers/2", json={"answer": marker}, headers=staff)
    assert r.status_code == 500 and marker not in r.text
    assert "partner answer not saved: IntegrityError" in caplog.text
    assert marker not in caplog.text
    assert staff_audit(owner_sql, tenant, "partner.answer_recorded") == []


# --- Activation and the exit gate -----------------------------------------------------------


async def test_3c_gate_connected_within_15_minutes_per_partner_and_in_aggregate(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    empty_programme(owner_sql)
    staff = await staff_headers(login, staff_email)
    staff_id = await user_id(client, staff)
    # Staff signed up long ago: a workspace staff made is not timed from that.
    signed_up(owner_sql, staff_id, T0 - timedelta(days=30))
    keys = ("fast", "edge", "slow", "never", "no_record", "other_cloud", "lost", "new")
    partners: dict[str, str] = {}
    admins: dict[str, dict[str, str]] = {}
    for key in keys:
        partners[key], admins[key] = await workspace(client, login, key)
    # Made by staff, for a customer: "staff_made" has a customer member since, "no_start" none.
    for key in ("staff_made", "no_start"):
        r = await client.post("/v1/tenants", json={"name": key, "countryCode": "NG"}, headers=staff)
        assert r.status_code == 201, r.text
        partners[key], admins[key] = r.json()["id"], staff
    customer_headers = await login()
    customer = await user_id(client, customer_headers)
    join(owner_sql, partners["staff_made"], customer)
    # The clock starts when the workspace's first member who is not staff signed up.
    starts: dict[str, str | None] = {
        key: signed_up(owner_sql, first_member(owner_sql, partners[key]), when)
        for key, when in (
            ("fast", T0),
            ("edge", T0),
            ("slow", T0),
            ("never", T0 - timedelta(days=1)),
            ("no_record", T0),
            ("other_cloud", T0),
            ("lost", T0),
        )
    }
    starts["staff_made"] = signed_up(owner_sql, customer, T0)
    starts["no_start"] = None
    # "new" signed up a moment ago.
    starts["new"] = first_member(owner_sql, partners["new"])

    async def aws(key: str, status: str = "healthy") -> str:
        return await aws_connection(client, owner_sql, partners[key], admins[key], status)

    ends: dict[str, str] = {}
    fast = await aws("fast")
    validated(owner_sql, partners["fast"], fast, T0 + timedelta(minutes=3), "failed")
    ends["fast"] = validated(owner_sql, partners["fast"], fast, T0 + timedelta(minutes=10))
    validated(owner_sql, partners["fast"], fast, T0 + timedelta(minutes=30))  # not the first
    edge = await aws("edge")
    ends["edge"] = validated(owner_sql, partners["edge"], edge, T0 + timedelta(seconds=900))
    slow = await aws("slow")
    ends["slow"] = validated(owner_sql, partners["slow"], slow, T0 + timedelta(minutes=40))
    made = await aws("staff_made")
    ends["staff_made"] = validated(
        owner_sql, partners["staff_made"], made, T0 + timedelta(minutes=10)
    )
    no_start = await aws("no_start")
    ends["no_start"] = validated(
        owner_sql, partners["no_start"], no_start, T0 + timedelta(minutes=5)
    )
    # A connection that never worked: still not connected.
    never = await aws("never", "failed")
    validated(owner_sql, partners["never"], never, T0 - timedelta(hours=20), "failed")
    # Healthy, but no AWS validation on record (its runs went with deleted data): couldn't check.
    await aws("no_record")
    # Another cloud connected (its validation worked and the funnel says so), not AWS: its own
    # status, never within. Its run is not the end.
    other = await aws("other_cloud")
    owner_sql("UPDATE cloud_connection SET provider = 'gcp' WHERE id = %s", other)
    validated(owner_sql, partners["other_cloud"], other, T0 + timedelta(minutes=5))
    at_step(owner_sql, partners["other_cloud"], "connected", T0 + timedelta(minutes=5))
    # A cloud connected at 5 minutes, but that connection's runs are gone; the AWS run on record
    # is at 40 minutes: the first connection may have been AWS, so couldn't check, not later.
    lost = await aws("lost")
    ends["lost"] = validated(owner_sql, partners["lost"], lost, T0 + timedelta(minutes=40))
    at_step(owner_sql, partners["lost"], "connected", T0 + timedelta(minutes=5))
    for tenant in partners.values():
        await add(client, staff, tenant)

    r = await client.get(BASE, headers=staff)
    assert r.status_code == 200, r.text
    body = r.json()
    rows = {p["workspaceName"]: p for p in body["partners"]}
    assert set(rows) == set(partners)
    connect = {k: rows[k]["connect"] for k in partners}
    assert {k: c["status"] for k, c in connect.items()} == {
        "fast": "within",
        "edge": "within",
        "staff_made": "within",
        "slow": "later",
        "never": "not_connected",
        "other_cloud": "other_cloud",
        "no_start": "couldnt_check",
        "no_record": "couldnt_check",
        "lost": "couldnt_check",
        "new": "too_soon",
    }
    assert connect["no_start"]["reason"] == "no_start_record"
    assert connect["no_record"]["reason"] == "no_connect_record"
    assert connect["lost"]["reason"] == "connected_earlier"
    assert connect["fast"]["seconds"] == 600 and connect["edge"]["seconds"] == 900
    assert connect["slow"]["seconds"] == 2400 and connect["staff_made"]["seconds"] == 600
    # A partner without an AWS time has no time at all: never zero.
    for key in ("no_start", "no_record", "other_cloud", "lost", "never", "new"):
        assert connect[key]["seconds"] is None, key
    # Each verdict names the rows it came from: the member's account and the validation run.
    for key in partners:
        assert connect[key]["startUserId"] == starts[key], key
        assert connect[key]["endRunId"] == ends.get(key), key
    assert datetime.fromisoformat(connect["fast"]["connectedAt"]) == T0 + timedelta(minutes=10)
    assert datetime.fromisoformat(connect["fast"]["startedAt"]) == T0
    assert datetime.fromisoformat(connect["staff_made"]["startedAt"]) == T0
    # What staff did in a workspace they made is not the customer acting.
    assert rows["staff_made"]["lastAction"] is None and rows["no_start"]["lastAction"] is None

    gate = body["gate"]
    assert gate == {
        "within": 3,
        "later": 1,
        "notConnected": 1,
        "otherCloud": 1,
        "tooSoon": 1,
        "couldntCheck": 3,
        "counted": 6,
        "share": "0.5000",
        "threshold": "0.60",
        # 3 of 9 is under 60%, but with the 3 that couldn't be checked it could be 6 of 9.
        "verdict": "cant_tell",
        "medianSeconds": 750,
        "windowSeconds": 900,
        "partnerTarget": 8,
    }
    assert body["totals"]["partners"] == 10
    # The funnel step is "a cloud connected" (any cloud): only two rows were seeded.
    assert body["totals"]["steps"]["connected"] == 2
    # Every partner listed gets a row in its own audit log (and only one per list).
    for tenant in partners.values():
        assert len(staff_audit(owner_sql, tenant, "partner.listed")) == 1


async def test_3c_gate_end_is_the_first_successful_aws_validation(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
    fake_aws,
) -> None:
    """End to end: a real (faked AWS) validation writes the run the measure ends at, in the
    same transaction as the funnel's ``connected`` row."""
    empty_programme(owner_sql)
    tenant, headers = await workspace(client, login)
    signed_up(owner_sql, first_member(owner_sql, tenant), datetime.now(UTC) - timedelta(minutes=5))
    account = "".join(secrets.choice("0123456789") for _ in range(12))
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account}, headers=headers
    )
    assert r.status_code == 201, r.text
    connection = r.json()["connection"]["id"]
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/{connection}/validate", headers=headers
    )
    assert r.status_code == 200, r.text
    [(run, finished)] = owner_sql(
        "SELECT id::text, finished_at FROM sync_run WHERE connection_id = %s "
        "AND job_type = 'connection.validate' AND status = 'succeeded'",
        connection,
    )
    assert owner_sql(
        "SELECT occurred_at FROM funnel_event WHERE tenant_id = %s AND event = 'connected'", tenant
    ) == [(finished,)]
    staff = await staff_headers(login, staff_email)
    await add(client, staff, tenant)
    [row] = (await client.get(BASE, headers=staff)).json()["partners"]
    assert row["connect"]["status"] == "within" and row["connect"]["endRunId"] == run
    assert 299 <= row["connect"]["seconds"] <= 900


async def test_3c_gate_share_is_null_without_a_partner_to_count(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    empty_programme(owner_sql)
    staff = await staff_headers(login, staff_email)
    body = (await client.get(BASE, headers=staff)).json()
    assert body["partners"] == [] and body["totals"]["partners"] == 0
    assert body["gate"]["share"] is None and body["gate"]["verdict"] == "cant_tell"
    assert body["gate"]["medianSeconds"] is None and body["gate"]["counted"] == 0
    # A workspace staff made, that no customer has joined yet: no start, couldn't check.
    r = await client.post(
        "/v1/tenants", json={"name": "Not yet", "countryCode": "NG"}, headers=staff
    )
    assert r.status_code == 201, r.text
    await add(client, staff, r.json()["id"])
    gate = (await client.get(BASE, headers=staff)).json()["gate"]
    assert gate["couldntCheck"] == 1 and gate["share"] is None and gate["verdict"] == "cant_tell"


async def test_3c_3_actions_are_counted_from_the_audit_log_with_their_rows(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    empty_programme(owner_sql)
    staff = await staff_headers(login, staff_email)
    tenant, _ = await workspace(client, login)
    rec_a, rec_b = str(uuid.uuid4()), str(uuid.uuid4())
    status = "recommendation.status_changed"
    acted = [
        audit_row(owner_sql, tenant, status, target=rec_a, after={"status": "in_progress"}),
        audit_row(owner_sql, tenant, status, target=rec_b, after={"status": "done"}),
    ]
    audit_row(owner_sql, tenant, status, target=rec_a, after={"status": "done"})  # same one
    audit_row(owner_sql, tenant, status, target=rec_b, after={"status": "assigned"})
    # The verification job and staff are not the customer acting.
    audit_row(owner_sql, tenant, status, "system", str(uuid.uuid4()), {"status": "done"})
    dismissed = audit_row(
        owner_sql, tenant, status, target=str(uuid.uuid4()), after={"status": "dismissed"}
    )
    budget = audit_row(owner_sql, tenant, "budget.created")
    alerts = audit_row(owner_sql, tenant, "alert_settings.updated")
    exports = [audit_row(owner_sql, tenant, "export.created") for _ in range(2)]
    audit_row(owner_sql, tenant, "export.created", actor="staff")
    report = audit_row(owner_sql, tenant, "report.sent")
    last = audit_row(owner_sql, tenant, "tenant.updated")
    audit_row(owner_sql, tenant, "connection.status_changed", actor="system")
    # Staff who are members of the workspace (helping it set up) act as users, but are not the
    # customer: none of their rows count, nor is any the last action.
    staff_id = await user_id(client, staff)
    join(owner_sql, tenant, staff_id)
    audit_row(owner_sql, tenant, "budget.created", actor_id=staff_id)
    staff_rec = str(uuid.uuid4())
    audit_row(
        owner_sql, tenant, status, target=staff_rec, after={"status": "done"}, actor_id=staff_id
    )
    audit_row(owner_sql, tenant, "tenant.updated", actor_id=staff_id)
    await add(client, staff, tenant)  # staff's own rows (partner.added) don't count either

    body = (await client.get(BASE, headers=staff)).json()
    [row] = body["partners"]
    actions = row["actions"]
    assert actions == {
        "recommendationsActedOn": {"count": 2, "auditIds": acted},
        "recommendationsDismissed": {"count": 1, "auditIds": [dismissed]},
        "budgetsCreated": {"count": 1, "auditIds": [budget]},
        "alertSettingsChanged": {"count": 1, "auditIds": [alerts]},
        "exportsMade": {"count": 2, "auditIds": exports},
        "reportsSent": {"count": 1, "auditIds": [report]},
    }
    assert row["lastAction"]["auditId"] == last
    assert body["totals"]["actions"] == {
        "recommendationsActedOn": 2,
        "recommendationsDismissed": 1,
        "budgetsCreated": 1,
        "alertSettingsChanged": 1,
        "exportsMade": 2,
        "reportsSent": 1,
    }
    # The detail reads the same, and is audited in both chains.
    detail = (await client.get(f"{BASE}/{tenant}", headers=staff)).json()
    assert detail["actions"] == actions
    assert staff_audit(owner_sql, tenant, "partner.viewed") == [{}]
    assert {"tenantId": tenant} in staff_audit(owner_sql, None, "partner.viewed")


async def test_activation_steps_name_their_funnel_rows(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    empty_programme(owner_sql)
    staff = await staff_headers(login, staff_email)
    tenant, headers = await workspace(client, login)
    steps = {
        "workspace_created": T0,
        "connect_started": T0 + timedelta(minutes=2),
        "connected": T0 + timedelta(minutes=9),
        "first_costs": T0 + timedelta(hours=20),
    }
    found = {event: at_step(owner_sql, tenant, event, when) for event, when in steps.items()}
    signed_up(owner_sql, first_member(owner_sql, tenant), T0)
    conn = await aws_connection(client, owner_sql, tenant, headers, "healthy")
    run = validated(owner_sql, tenant, conn, steps["connected"])
    await add(client, staff, tenant)
    [row] = (await client.get(BASE, headers=staff)).json()["partners"]
    shown = {
        key: None if step is None else (step["eventId"], datetime.fromisoformat(step["at"]))
        for key, step in row["steps"].items()
    }
    assert shown == {
        "workspaceCreated": (found["workspace_created"], steps["workspace_created"]),
        "connectStarted": (found["connect_started"], steps["connect_started"]),
        "connected": (found["connected"], steps["connected"]),
        "firstCosts": (found["first_costs"], steps["first_costs"]),
        "firstRecommendation": None,
    }
    assert row["connect"]["status"] == "within" and row["connect"]["seconds"] == 540
    assert row["connect"]["endRunId"] == run
    assert row["lastAction"]["auditId"] > 0  # tenant.created, by the person who made it


# --- Row-level security ---------------------------------------------------------------------


async def test_answers_have_no_cross_workspace_read(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
    as_app: psycopg.Connection,  # noqa: F811
) -> None:
    """The staff list scope (analytics read) finds which workspaces are partners, never their
    answers. The answers need both the workspace's scope and the staff analytics scope (opened
    only after the platform-admin and MFA checks): a workspace's own scope, as its members'
    requests run, neither reads nor writes them."""
    staff = await staff_headers(login, staff_email)
    a, _ = await workspace(client, login)
    b, _ = await workspace(client, login)
    for tenant in (a, b):
        await add(client, staff, tenant)
        await client.put(f"{BASE}/{tenant}/answers/1", json={"answer": "x"}, headers=staff)
    with as_app.transaction(force_rollback=True):
        as_app.execute("SELECT set_config('app.analytics_read', 'on', true)")
        listed = as_app.execute(
            "SELECT count(*) FROM design_partner WHERE tenant_id = ANY(%s::uuid[])", ([a, b],)
        ).fetchone()
        answers = as_app.execute("SELECT count(*) FROM design_partner_answer").fetchone()
        assert listed == (2,) and answers == (0,)
    with as_app.transaction(force_rollback=True):
        as_app.execute("SELECT set_config('app.tenant_id', %s, true)", (b,))
        assert as_app.execute("SELECT count(*) FROM design_partner_answer").fetchone() == (0,)
        as_app.execute("SELECT set_config('app.analytics_read', 'on', true)")
        seen = as_app.execute(
            "SELECT DISTINCT tenant_id::text FROM design_partner_answer"
        ).fetchall()
        assert seen == [(b,)]
    with as_app.transaction(force_rollback=True):
        as_app.execute("SELECT set_config('app.tenant_id', %s, true)", (b,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_app.execute(
                "INSERT INTO design_partner_answer (tenant_id, question, answer) "
                "VALUES (%s, 2, 'written by a member')",
                (b,),
            )


async def test_partner_rows_are_added_and_removed_only_in_the_staff_scope(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
    as_app: psycopg.Connection,  # noqa: F811
) -> None:
    """Review of #226 round 2 (N4): adding or removing a partner needs the workspace's scope and
    the staff analytics scope, as the answers do. With the workspace's scope alone (as its own
    members' requests run) a partner row could be deleted, and the cascade would take the
    answers that scope cannot read."""
    staff = await staff_headers(login, staff_email)
    b, _ = await workspace(client, login)
    c, _ = await workspace(client, login)
    await add(client, staff, b)
    r = await client.put(f"{BASE}/{b}/answers/1", json={"answer": "x"}, headers=staff)
    assert r.status_code == 200, r.text
    with as_app.transaction(force_rollback=True):
        as_app.execute("SELECT set_config('app.tenant_id', %s, true)", (b,))
        # The workspace's scope still reads its own partner row (tenant_isolation, reads only)...
        assert as_app.execute("SELECT count(*) FROM design_partner").fetchone() == (1,)
        # ...but cannot remove it, nor the answers with it.
        gone = as_app.execute("DELETE FROM design_partner WHERE tenant_id = %s", (b,))
        assert gone.rowcount == 0
    with as_app.transaction(force_rollback=True):
        as_app.execute("SELECT set_config('app.tenant_id', %s, true)", (c,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_app.execute("INSERT INTO design_partner (tenant_id) VALUES (%s)", (c,))
    assert owner_sql("SELECT count(*) FROM design_partner_answer WHERE tenant_id = %s", b) == [(1,)]
    # With both scopes on, as the partner routes run, staff add and remove partners.
    with as_app.transaction(force_rollback=True):
        as_app.execute(
            "SELECT set_config('app.tenant_id', %s, true), "
            "set_config('app.analytics_read', 'on', true)",
            (c,),
        )
        assert (
            as_app.execute("INSERT INTO design_partner (tenant_id) VALUES (%s)", (c,)).rowcount == 1
        )
        assert as_app.execute("DELETE FROM design_partner WHERE tenant_id = %s", (c,)).rowcount == 1


# --- Migration 0087 -------------------------------------------------------------------------


def partner_tables(conn: psycopg.Connection) -> list[tuple[object, ...]]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT c.relname, c.relrowsecurity AND c.relforcerowsecurity, "
            "(SELECT string_agg(policyname, ',' ORDER BY policyname) FROM pg_policies p "
            " WHERE p.tablename = c.relname), "
            "(SELECT string_agg(privilege_type, ',' ORDER BY privilege_type) "
            " FROM information_schema.role_table_grants g WHERE g.table_name = c.relname "
            " AND g.grantee = 'cloudoptics_app') "
            "FROM pg_class c WHERE c.relname IN ('design_partner', 'design_partner_answer') "
            "ORDER BY 1"
        ).fetchall()
    ]


def test_0087_round_trip_as_a_plain_owner() -> None:
    script = ScriptDirectory.from_config(Config(str(API_DIR / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()
    revision = script.get_revision("0087")
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision
    with plain_owner(before) as (cfg, name):
        command.upgrade(cfg, "0087")
        with psycopg.connect(_with_db(ADMIN_URL, name), autocommit=True) as conn:
            up = partner_tables(conn)
            assert up == [
                (
                    "design_partner",
                    True,
                    "analytics_read,staff_add,staff_remove,tenant_isolation",
                    "DELETE,INSERT,SELECT",
                ),
                ("design_partner_answer", True, "staff_notes", "DELETE,INSERT,SELECT,UPDATE"),
            ]
            # The answers need the workspace's scope and the staff analytics scope, both ways.
            [(qual, check)] = conn.execute(
                "SELECT qual, with_check FROM pg_policies WHERE tablename = 'design_partner_answer'"
            ).fetchall()
            for clause in (qual, check):
                assert "app_current_tenant()" in clause and "app_analytics_reader()" in clause
            # A partner is added and removed with both as well; the workspace's scope reads only.
            policies = {
                name: (cmd, qual, check)
                for name, cmd, qual, check in conn.execute(
                    "SELECT policyname, cmd, qual, with_check FROM pg_policies "
                    "WHERE tablename = 'design_partner'"
                ).fetchall()
            }
            assert policies["tenant_isolation"][0] == "SELECT"
            assert policies["analytics_read"][0] == "SELECT"
            assert policies["staff_add"][0] == "INSERT" and policies["staff_remove"][0] == "DELETE"
            for clause in (policies["staff_add"][2], policies["staff_remove"][1]):
                assert "app_current_tenant()" in clause and "app_analytics_reader()" in clause
            # Who added or recorded is a staff member's user id, set to NULL when that account
            # goes; everything else goes with the workspace.
            assert conn.execute(
                "SELECT conrelid::regclass::text, confrelid::regclass::text, confdeltype "
                "FROM pg_constraint WHERE contype = 'f' "
                "AND conrelid IN ('design_partner'::regclass, 'design_partner_answer'::regclass) "
                "ORDER BY 1, 2"
            ).fetchall() == [
                ("design_partner", "app_user", "n"),
                ("design_partner", "tenant", "c"),
                ("design_partner_answer", "app_user", "n"),
                ("design_partner_answer", "design_partner", "c"),
                ("design_partner_answer", "tenant", "c"),
            ]
            command.downgrade(cfg, before)
            assert partner_tables(conn) == []
            command.upgrade(cfg, "0087")
            assert partner_tables(conn) == up


# --- The web's captures ---------------------------------------------------------------------

ROW_ID_KEYS = {"eventId", "auditId"}


def row_ids(value: Any, seen: dict[int, int]) -> Any:
    """The same JSON on every run: funnel and audit row ids numbered by first sight."""

    def one(n: Any) -> Any:
        return n if n is None else seen.setdefault(n, len(seen) + 1)

    if isinstance(value, list):
        return [row_ids(v, seen) for v in value]
    if isinstance(value, dict):
        return {
            k: [one(n) for n in v]
            if k == "auditIds"
            else one(v)
            if k in ROW_ID_KEYS
            else row_ids(v, seen)
            for k, v in value.items()
        }
    return value


async def test_partner_captures_written(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    """``apps/web/src/api/__fixtures__/partners.list.json`` and ``partners.detail.json``: what
    the staff page parses (apps/web/src/api/partners.test.ts)."""
    empty_programme(owner_sql)
    staff = await staff_headers(login, staff_email)
    tenant, headers = await workspace(client, login, "Capture Ltd")
    at_step(owner_sql, tenant, "workspace_created", T0)
    signed_up(owner_sql, first_member(owner_sql, tenant), T0)
    at_step(owner_sql, tenant, "connected", T0 + timedelta(minutes=12))
    conn = await aws_connection(client, owner_sql, tenant, headers, "healthy")
    validated(owner_sql, tenant, conn, T0 + timedelta(minutes=12))
    audit_row(owner_sql, tenant, "budget.created")
    await add(client, staff, tenant)
    await client.put(f"{BASE}/{tenant}/answers/1", json={"answer": "Sample answer"}, headers=staff)
    listing = (await client.get(BASE, headers=staff)).json()
    detail = (await client.get(f"{BASE}/{tenant}", headers=staff)).json()
    ids: dict[str, str] = {}
    rows: dict[int, int] = {}
    for name, value in (("partners.list.json", listing), ("partners.detail.json", detail)):
        value = json.loads(json.dumps(value).replace(staff_email, "staff@cloudoptics.example"))
        value = row_ids(value, rows)
        path = WEB_FIXTURES / name
        path.write_text(
            json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        assert json.loads(path.read_text(encoding="utf-8"))
