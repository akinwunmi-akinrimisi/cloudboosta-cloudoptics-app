"""A Jira issue from a recommendation (PRD v2 4b-JIRA, ADR-033 §6) against the fake Atlassian:
what the issue says, one issue however often it is asked for, who may ask, the outbox job's
outcomes (created; 429 waits for Retry-After; refused; unconfirmed never sent again on its own;
a refused renewal), the sweep, and no database connection held while Jira is called. Writes the
captures the web app's contract test reads (``jira.status.json``, ``jira.issues.json``)."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fake_jira import (
    SITE_URL,
    FakeAtlassian,
    check_adf,
    error_collection,
    installed,
    rate_limited,
)
from httpx import AsyncClient
from test_costmap_group_routes import WEB_FIXTURES
from test_data_deletion import member, workspace
from test_jira_oauth import audit_actions, base, connect, connect_ready, expire_access, row
from test_outside_calls import NOTHING_HELD, Gate, while_outside

from cloudoptics.integrations.jira import jobs

Sql = Callable[..., list[tuple[Any, ...]]]
EVIDENCE = [
    {"kind": "state", "value": "available"},
    {"kind": "created", "value": "2026-01-02T03:04:05Z"},
    {"kind": "idleDays", "value": 40},
]
FIX = {
    "steps": ["aws ec2 delete-volume --volume-id vol-0abc"],
    "rollback": [],
    "checklist": ["Take a snapshot of vol-0abc", "Delete the volume"],
}


@pytest.fixture
def jira(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAtlassian]:
    yield from installed(monkeypatch)


def seed_recommendation(
    owner_sql: Sql, tenant: str, title: str = "Delete the unattached volume vol-0abc"
) -> str:
    rec = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO recommendation (id, tenant_id, fingerprint, type, rule_id, rule_version, "
        "rule_config, generation_id, provider_account_id, region_id, resource_id, title, "
        "cost_now_usd_month, cost_after_usd_month, savings_basis, effort, reversibility, "
        "risk_score, risk_level, confidence, priority_score, engine_version, evidence, fix) "
        "VALUES (%s, %s, %s, 'delete_unattached_volume', 'R1_unattached_ebs', 1, '{}', 1, "
        "'111122223333', 'eu-west-2', 'vol-0abc', %s, 12.5, 0, 'list_price', 'S', "
        "'with_snapshot', 10, 'low', 'high', 1, 'test', %s, %s)",
        rec,
        tenant,
        rec,
        title,
        json.dumps(EVIDENCE),
        json.dumps(FIX),
    )
    return rec


def issue_path(tenant: str, rec: str) -> str:
    return f"/v1/tenants/{tenant}/recommendations/{rec}/jira-issue"


async def ask(
    client: AsyncClient, tenant: str, rec: str, headers: dict[str, str], **body: Any
) -> httpx.Response:
    r = await client.post(issue_path(tenant, rec), json=body or None, headers=headers)
    await jobs.settle()
    return r


async def links(client: AsyncClient, tenant: str, rec: str, headers: dict[str, str]) -> list[Any]:
    r = await client.get(issue_path(tenant, rec), headers=headers)
    assert r.status_code == 200, r.text
    return list(r.json()["items"])


def link_row(owner_sql: Sql, rec: str) -> dict[str, Any]:
    found = owner_sql(
        "SELECT status, error_code, attempts, not_before, issue_key FROM jira_issue_link "
        "WHERE recommendation_id = %s",
        rec,
    )
    assert len(found) == 1
    keys = ("status", "error_code", "attempts", "not_before", "issue_key")
    return dict(zip(keys, found[0], strict=True))


def capture(name: str, value: Any, ids: dict[str, str]) -> None:
    """The web app's contract fixture: ids and times made stable."""
    text = json.dumps(value, indent=2, sort_keys=True)
    for real, stable in ids.items():
        text = text.replace(real, stable)
    path = WEB_FIXTURES / name
    path.write_text(text + "\n", "utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))


async def ready(client: AsyncClient, login, owner_sql: Sql, fake: FakeAtlassian) -> tuple:  # type: ignore[no-untyped-def]
    tenant, admin = await workspace(client, login)
    await connect_ready(client, tenant, admin, fake)
    rec = seed_recommendation(owner_sql, tenant)
    return tenant, admin, rec


# --- creating ----------------------------------------------------------------------------------


async def test_a_member_creates_the_issue_and_the_recommendation_shows_it(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, _, rec = await ready(client, login, owner_sql, jira)
    someone = await member(client, login, owner_sql, tenant, "member")
    r = await ask(client, tenant, rec, someone)
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued"
    [link] = await links(client, tenant, rec, someone)
    assert link["status"] == "created" and link["errorCode"] is None
    assert link["issueKey"] == "EX-21"
    assert link["issueUrl"] == f"{SITE_URL}/browse/EX-21"
    assert link["siteUrl"] == SITE_URL

    [issue] = jira.issues
    fields = issue["fields"]
    assert fields["project"] == {"id": "10000"} and fields["issuetype"] == {"id": "10002"}
    assert fields["summary"] == "Delete the unattached volume vol-0abc"
    assert check_adf(fields["description"]) == []
    words = json.dumps(fields["description"])
    for part in (
        "Cloudoptics found a saving: Delete the unattached volume vol-0abc",
        "Kind: Unattached volume.",
        "Monthly saving",
        "Take a snapshot of vol-0abc",
        "Idle for (days): 40",
        "AWS account 111122223333, eu-west-2, vol-0abc",
        f"/recommendations/{rec}",
    ):
        assert part in words, part
    # Commands stay in Cloudoptics, behind the link.
    assert "delete-volume" not in words
    assert audit_actions(owner_sql, tenant)[-2:] == ["jira.issue_requested", "jira.issue_created"]

    status = (await client.get(base(tenant), headers=someone)).json()
    capture(
        "jira.status.json",
        status,
        {status["connectedAt"]: "2026-12-25T09:00:00Z"},
    )
    capture(
        "jira.issues.json",
        {"items": [link]},
        {
            link["id"]: "00000000-0000-4000-8000-000000000021",
            rec: "00000000-0000-4000-8000-000000000001",
            link["requestedAt"]: "2026-12-25T09:01:00Z",
            link["createdAt"]: "2026-12-25T09:01:02Z",
        },
    )


async def test_asking_twice_or_at_once_makes_one_issue(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    first, second = await asyncio.gather(
        client.post(issue_path(tenant, rec), headers=admin),
        client.post(issue_path(tenant, rec), headers=admin),
    )
    await jobs.settle()
    assert sorted([first.status_code, second.status_code]) in ([200, 202], [202, 202])
    assert first.json()["id"] == second.json()["id"]
    again = await ask(client, tenant, rec, admin)
    assert again.status_code == 200
    assert again.json()["status"] == "created" and again.json()["issueKey"] == "EX-21"
    await jobs.sweep()
    assert len(jira.issues) == 1
    assert len(await links(client, tenant, rec, admin)) == 1


async def test_who_may_ask(client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql) -> None:
    tenant, _, rec = await ready(client, login, owner_sql, jira)
    viewer = await member(client, login, owner_sql, tenant, "viewer")
    r = await ask(client, tenant, rec, viewer)
    assert r.status_code == 403, r.text
    assert await links(client, tenant, rec, viewer) == []
    # Another workspace's recommendation: not found, nothing written.
    other, other_admin = await workspace(client, login)
    await connect_ready(client, other, other_admin, jira)
    r = await ask(client, other, rec, other_admin)
    assert r.status_code == 404, r.text
    assert owner_sql("SELECT count(*) FROM jira_issue_link WHERE recommendation_id = %s", rec) == [
        (0,)
    ]
    assert jira.issues == []


async def test_not_ready_says_who_can_fix_it(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin = await workspace(client, login)
    rec = seed_recommendation(owner_sql, tenant)
    r = await ask(client, tenant, rec, admin)
    assert (r.status_code, r.json()["code"]) == (409, "jira_not_ready")
    await connect(client, tenant, admin, jira)  # no project chosen yet
    r = await ask(client, tenant, rec, admin)
    assert (r.status_code, r.json()["code"]) == (409, "jira_not_ready")
    assert jira.issues == []


# --- the job's outcomes ------------------------------------------------------------------------


def create_calls(fake: FakeAtlassian) -> int:
    return sum(1 for c in fake.calls if c.endswith("/rest/api/3/issue"))


async def test_a_429_on_create_is_not_sent_again_on_its_own(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    """Atlassian: "Only retry if the API is idempotent and the response includes a Retry-After
    header". Create issue is not idempotent, so after a 429 nothing sends it again by itself;
    the person may ask again once Retry-After has passed."""
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    jira.scripted["/rest/api/3/issue"] = [rate_limited(120)]
    started = datetime.now(UTC)
    assert (await ask(client, tenant, rec, admin)).status_code == 202
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "rate_limited")
    assert failed["attempts"] == 1
    # Retry-After is the minimum wait.
    assert failed["not_before"] >= started + timedelta(seconds=119)
    await jobs.sweep()
    assert link_row(owner_sql, rec)["status"] == "failed"
    assert create_calls(jira) == 1 and jira.issues == []
    # Asking again before Retry-After has passed: told when, nothing sent.
    r = await ask(client, tenant, rec, admin)
    assert (r.status_code, r.json()["code"]) == (503, "jira_unavailable"), r.text
    assert 1 <= int(r.headers["Retry-After"]) <= 120
    assert create_calls(jira) == 1
    owner_sql(
        "UPDATE jira_issue_link SET not_before = now() - interval '1 second' "
        "WHERE recommendation_id = %s",
        rec,
    )
    r = await ask(client, tenant, rec, admin)
    assert r.status_code == 202, r.text
    done = link_row(owner_sql, rec)
    assert done["status"] == "created" and create_calls(jira) == 2
    assert len(jira.issues) == 1


async def test_a_renewal_rate_limited_too_often_fails(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    """A 429 before Create issue was sent (the token renewal) is tried again later, with
    Retry-After as the minimum wait, up to MAX_ATTEMPTS."""
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    expire_access(owner_sql, tenant)
    busy = [httpx.Response(429, headers={"Retry-After": "1"}) for _ in range(jobs.MAX_ATTEMPTS)]
    jira.scripted["/oauth/token"] = busy
    started = datetime.now(UTC)
    await ask(client, tenant, rec, admin)
    waiting = link_row(owner_sql, rec)
    assert (waiting["status"], waiting["error_code"]) == ("queued", "rate_limited")
    assert waiting["not_before"] >= started + timedelta(seconds=1)
    for _ in range(jobs.MAX_ATTEMPTS - 1):
        owner_sql(
            "UPDATE jira_issue_link SET not_before = now() - interval '1 second' "
            "WHERE recommendation_id = %s",
            rec,
        )
        await jobs.sweep()
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "rate_limited")
    assert failed["attempts"] == jobs.MAX_ATTEMPTS
    assert create_calls(jira) == 0 and jira.issues == []


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500, json={"errorMessages": ["Internal server error"], "errors": {}}),
        httpx.Response(201, text="not json"),
        httpx.ReadTimeout,
    ],
    ids=["500", "unreadable-201", "read-timeout"],
)
async def test_an_unconfirmed_issue_is_never_sent_again_on_its_own(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, answer: Any
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    if isinstance(answer, httpx.Response):
        jira.scripted["/rest/api/3/issue"] = [answer]
    else:
        jira.network["/rest/api/3/issue"] = answer
    await ask(client, tenant, rec, admin)
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "unconfirmed")
    await jobs.sweep()
    sent = sum(1 for c in jira.calls if c.endswith("/rest/api/3/issue"))
    assert sent == 1
    # Asking again needs the person to say they checked Jira.
    r = await ask(client, tenant, rec, admin)
    assert (r.status_code, r.json()["code"]) == (409, "jira_unconfirmed")
    r = await ask(client, tenant, rec, admin, checkedJira=True)
    assert r.status_code == 202, r.text
    assert link_row(owner_sql, rec)["status"] == "created"
    assert audit_actions(owner_sql, tenant).count("jira.issue_failed") == 1


async def test_a_refusal_fails_and_asking_again_retries(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    jira.scripted["/rest/api/3/issue"] = [
        httpx.Response(
            400, json={"errorMessages": [], "errors": {"summary": "Field 'summary' is required"}}
        )
    ]
    await ask(client, tenant, rec, admin)
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "jira_refused")
    r = await ask(client, tenant, rec, admin)
    assert r.status_code == 202
    assert link_row(owner_sql, rec)["status"] == "created"


async def test_a_401_renews_once_then_creates(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    jira.access.clear()
    await ask(client, tenant, rec, admin)
    assert link_row(owner_sql, rec)["status"] == "created"
    assert row(owner_sql, tenant)["token_version"] == 2


async def test_a_401_after_renewal_is_a_refusal(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    jira.scripted["/rest/api/3/issue"] = [
        error_collection(401, "Unauthorized"),
        error_collection(401, "Unauthorized"),
    ]
    await ask(client, tenant, rec, admin)
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "jira_refused")
    assert sum(1 for c in jira.calls if c.endswith("/rest/api/3/issue")) == 2


async def test_a_refused_renewal_fails_the_issue_and_asks_for_a_new_sign_in(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    jira.refused_refresh.update(jira.live_refresh_tokens())
    expire_access(owner_sql, tenant)
    await ask(client, tenant, rec, admin)
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "reconnect")
    assert row(owner_sql, tenant)["status"] == "reconnect"
    assert jira.issues == []
    r = await ask(client, tenant, rec, admin)
    assert (r.status_code, r.json()["code"]) == (409, "jira_reconnect")


async def test_a_jira_that_does_not_answer_is_tried_again_later(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    jira.network["/rest/api/3/issue"] = httpx.ConnectError
    await ask(client, tenant, rec, admin)
    waiting = link_row(owner_sql, rec)
    assert (waiting["status"], waiting["error_code"]) == ("queued", "unavailable")


async def test_the_site_changed_after_asking(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    monkeypatch.setattr(jobs, "start_after_commit", lambda *a: None)
    assert (await ask(client, tenant, rec, admin)).status_code == 202
    owner_sql("UPDATE jira_connection SET cloud_id = 'other-site' WHERE tenant_id = %s", tenant)
    await jobs.sweep()
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "site_changed")
    owner_sql("DELETE FROM jira_connection WHERE tenant_id = %s", tenant)
    owner_sql(
        "UPDATE jira_issue_link SET status = 'queued', error_code = NULL "
        "WHERE recommendation_id = %s",
        rec,
    )
    await jobs.sweep()
    assert link_row(owner_sql, rec)["error_code"] == "not_connected"
    assert jira.issues == []


async def test_a_link_left_sending_becomes_unconfirmed(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    monkeypatch.setattr(jobs, "start_after_commit", lambda *a: None)
    await ask(client, tenant, rec, admin)
    owner_sql(
        "UPDATE jira_issue_link SET status = 'sending', sending_at = now() - interval '14 minutes' "
        "WHERE recommendation_id = %s",
        rec,
    )
    await jobs.sweep()
    assert link_row(owner_sql, rec)["status"] == "sending"  # not stale yet
    owner_sql(
        "UPDATE jira_issue_link SET sending_at = now() - interval '16 minutes' "
        "WHERE recommendation_id = %s",
        rec,
    )
    assert await jobs.sweep() == {"queued": 0, "unconfirmed": 1}
    failed = link_row(owner_sql, rec)
    assert (failed["status"], failed["error_code"]) == ("failed", "unconfirmed")
    assert jira.issues == []


async def test_creating_the_issue_holds_no_database_connection(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    gate = Gate(calls=1)

    async def stop_at_create(request: httpx.Request) -> None:
        if request.method == "POST" and request.url.path.endswith("/rest/api/3/issue"):
            await gate.astop()

    jira.before = stop_at_create
    r = await client.post(issue_path(tenant, rec), headers=admin)
    assert r.status_code == 202
    seen = await while_outside(gate, owner_sql)
    await jobs.settle()
    assert seen == NOTHING_HELD
    assert link_row(owner_sql, rec)["status"] == "created"


async def test_queue_mode_queues_the_job_after_commit(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    queued: list[dict[str, Any]] = []

    async def fake_defer(app: Any, name: str, lock: str, run_lock: str, **kw: Any) -> None:
        queued.append({"name": name, "lock": lock, "run_lock": run_lock, **kw})

    monkeypatch.setattr("cloudoptics.integrations.jira.jobs.defer_once", fake_defer)
    monkeypatch.setattr("cloudoptics.platform.jobs.get_job_app", lambda: object())
    from cloudoptics.platform.settings import get_settings

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    assert (await ask(client, tenant, rec, admin)).status_code == 202
    [job] = queued
    link_id = link_row(owner_sql, rec)
    assert job["name"] == jobs.CREATE_TASK
    assert job["run_lock"] == f"jira:{tenant}"
    assert job["lock"].startswith("jira-issue:") and "schedule_at" not in job
    assert link_id["status"] == "queued"  # the worker sends it
    # A wait before Create issue was sent (a 429 to the renewal) queues the next run for when
    # it is due.
    expire_access(owner_sql, tenant)
    jira.scripted["/oauth/token"] = [httpx.Response(429, headers={"Retry-After": "60"})]
    assert await jobs.send(uuid.UUID(tenant), uuid.UUID(job["link_id"])) == "queued"
    later = queued[-1]
    assert later["lock_mode"] == "mutex" and later["schedule_at"] > datetime.now(UTC)


async def test_a_job_delivered_twice_sends_once(
    client: AsyncClient, login, jira: FakeAtlassian, owner_sql: Sql, monkeypatch
) -> None:
    """A job may run more than once (the queue and the sweep, a worker lost mid-run): only the
    run that claims the queued row sends."""
    tenant, admin, rec = await ready(client, login, owner_sql, jira)
    queued: list[dict[str, Any]] = []

    async def fake_defer(app: Any, name: str, lock: str, run_lock: str, **kw: Any) -> None:
        queued.append(kw)

    monkeypatch.setattr("cloudoptics.integrations.jira.jobs.defer_once", fake_defer)
    monkeypatch.setattr("cloudoptics.platform.jobs.get_job_app", lambda: object())
    from cloudoptics.platform.settings import get_settings

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    assert (await ask(client, tenant, rec, admin)).status_code == 202
    t, link = uuid.UUID(tenant), uuid.UUID(queued[0]["link_id"])
    outcomes = await asyncio.gather(jobs.send(t, link), jobs.send(t, link))
    assert sorted(outcomes) == ["created", "skipped"]
    assert await jobs.send(t, link) == "skipped"
    assert create_calls(jira) == 1 and len(jira.issues) == 1
