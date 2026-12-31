"""PRD v2 REV, the founder weekly review (ADR-038): AC1 it replaces the weekly digest behind
``Settings.weekly_review``, Monday from 07:00 in the workspace's time zone, once per person and
week (never both kinds, across a retry and a switch during the day); AC2 one page: spend on
complete days, the month-end forecast, the budget alert check, credits and at most five
actions; AC3 each action's owner, saving, risk and steps; AC4 Done and Not relevant from the
app, and dismissals in the ranking; PRD v2 CRD AC4 the cut list in the review. The link flow is
``test_review_links``; the words (AC5) are ``test_review_words``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import yaml
from httpx import AsyncClient
from sqlalchemy import text
from test_anomalies import cost
from test_budgets import ACCOUNT, workspace
from test_crd import bills
from test_digest import gbp_rates, member, recommendation
from test_invites import Outbox, outbox  # noqa: F401 (fixture)

from cloudoptics.notifications import email as email_mod
from cloudoptics.notifications.email import Email, PostmarkMailer, set_mailer
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.jobs import get_job_app
from cloudoptics.platform.settings import Settings, get_settings
from cloudoptics.reporting import digest, jobs, review
from cloudoptics.reporting import review_words as words

WEEK = date(2026, 10, 19)  # a Monday
MONDAY = datetime(2026, 10, 26, 6, 30, tzinfo=UTC)  # 07:30 in Lagos, the next Monday
SPECS = [
    Path(__file__).resolve().parents[3] / "infra" / "digitalocean" / name
    for name in ("app.yaml", "app.production.yaml")
]


@pytest.fixture
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "weekly_review", True)
    monkeypatch.setattr(get_settings(), "app_url", "https://app.example")


def at(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """The weekly job's clock."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return now if tz is None else now.astimezone(tz)

    monkeypatch.setattr(jobs, "datetime", Clock)


async def send(tid: str, now: datetime = MONDAY) -> int:
    return await review.send_due(uuid.UUID(tid), now)


def lines(owner_sql, tid: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT kind, status, recipients[1] FROM notification WHERE tenant_id = %s "
        "AND dedupe_key LIKE 'digest:%%' ORDER BY recipients[1]",
        tid,
    )


def two_weeks(owner_sql, tenant: dict[str, Any], connection: str) -> None:  # type: ignore[no-untyped-def]
    """USD 10 a day the week before, 20 a day last week, and a day of the new week."""
    for i in range(7):
        cost(owner_sql, tenant, connection, WEEK - timedelta(days=7 - i), 10)
        cost(owner_sql, tenant, connection, WEEK + timedelta(days=i), 20)
    cost(owner_sql, tenant, connection, WEEK + timedelta(days=7), 4)


def barrier(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, name: str, n: int = 2,
    timeout: float = 1.5,
) -> None:  # fmt: skip
    """Hold each caller of ``module.name`` until ``n`` have arrived (or ``timeout``), so racing
    requests or job runs reach that step together: two requests through the test client
    otherwise start about 90 ms apart, and one can finish in the gap. A lock taken earlier
    makes the others wait before the barrier; the timeout then lets the holder go on."""
    real = getattr(module, name)
    state = {"arrived": 0}
    ready = asyncio.Event()

    async def held(*a: Any, **kw: Any) -> Any:
        state["arrived"] += 1
        if state["arrived"] >= n:
            ready.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ready.wait(), timeout)
        return await real(*a, **kw)

    monkeypatch.setattr(module, name, held)


async def second_connection(
    client: AsyncClient, tid: str, admin: dict[str, str], account: str
) -> str:
    r = await client.post(
        f"/v1/tenants/{tid}/connections",
        json={"awsAccountId": account, "accountType": "standalone"},
        headers=admin,
    )
    assert r.is_success, r.text
    return str(r.json()["connection"]["id"])


def stuck_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "outcome is unknown" in r.getMessage()
    ]


def _spec_keys(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [str(node["key"])] if "key" in node else []
        return found + [k for child in node.values() for k in _spec_keys(child)]
    if isinstance(node, list):
        return [k for child in node for k in _spec_keys(child)]
    return []


def test_rev_ac1_off_by_default_and_no_deployment_turns_it_on() -> None:
    assert Settings.model_fields["weekly_review"].default is False
    for spec in SPECS:
        keys = _spec_keys(yaml.safe_load(spec.read_text(encoding="utf-8")))
        assert "CLOUDOPTICS_ENVIRONMENT" in keys  # the walk reads the spec's env lists
        assert "CLOUDOPTICS_WEEKLY_REVIEW" not in keys, spec.name


def test_rev_ac1_due_on_monday_from_seven_in_lagos_and_in_utc_minus_five() -> None:
    lagos, bogota = digest.zone("Africa/Lagos"), digest.zone("America/Bogota")  # UTC+1, UTC-5
    assert digest.due(datetime(2026, 10, 26, 5, 59, tzinfo=UTC), lagos) is None  # 06:59
    assert digest.due(datetime(2026, 10, 26, 6, 0, tzinfo=UTC), lagos) == WEEK  # 07:00
    # UTC-5: Monday in UTC but still Sunday there; then Monday 07:00 there; then Tuesday in UTC
    # but still Monday 23:30 there; then Tuesday there.
    assert digest.due(datetime(2026, 10, 26, 2, 0, tzinfo=UTC), bogota) is None
    assert digest.due(datetime(2026, 10, 26, 11, 59, tzinfo=UTC), bogota) is None
    assert digest.due(datetime(2026, 10, 26, 12, 0, tzinfo=UTC), bogota) == WEEK
    assert digest.due(datetime(2026, 10, 27, 4, 30, tzinfo=UTC), bogota) == WEEK
    assert digest.due(datetime(2026, 10, 27, 5, 0, tzinfo=UTC), bogota) is None


async def test_rev_ac1_switch_off_the_weekly_job_sends_todays_digest(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    monkeypatch,
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, MONDAY)
    at(monkeypatch, MONDAY)
    assert get_settings().weekly_review is False
    assert await jobs.weekly(tid) == 1
    assert [m.tag for m in outbox.sent] == ["weekly-digest"]
    assert outbox.sent[0].subject.startswith("Your AWS week: ")
    assert outbox.sent[0].links_untracked is False
    assert [k for k, _, _ in lines(owner_sql, tid)] == ["weekly_digest"]
    assert owner_sql("SELECT count(*) FROM weekly_review WHERE tenant_id = %s", tid) == [(0,)]
    assert owner_sql("SELECT count(*) FROM review_link WHERE tenant_id = %s", tid) == [(0,)]
    # Off, the review's routes are not there.
    r = await client.get(f"/v1/tenants/{tid}/review", headers=admin)
    assert r.status_code == 404
    r = await client.post("/v1/review-link/check", json={"token": "x"})
    assert r.status_code == 404


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac1_on_one_review_per_person_per_monday_never_both_across_a_retry(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    me = (await client.get("/v1/me", headers=admin)).json()
    member_email, _ = await member(client, login, owner_sql, tenant, "member")
    viewer_email, _ = await member(client, login, owner_sql, tenant, "viewer")
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, MONDAY)
    everyone = sorted([me["email"].lower(), member_email, viewer_email])

    failing, working = Outbox(fail=True), Outbox()
    set_mailer(failing)
    try:
        assert await send(tid, MONDAY - timedelta(hours=1)) == 0  # 06:30 in Lagos: not yet
        assert await send(tid) == 0  # Postmark refused: the lines say failed
        assert {s for _, s, _ in lines(owner_sql, tid)} == {"failed"}
        set_mailer(working)
        at(monkeypatch, MONDAY + timedelta(hours=1))
        assert await jobs.weekly(tid) == 3  # the hourly retry, through the job
        assert sorted(m.to[0] for m in working.sent) == everyone
        assert {m.tag for m in working.sent} == {"weekly-review"}
        assert all(m.links_untracked for m in working.sent)
        assert all(m.subject == "Your weekly review for Acme Pay: 1 thing to do"
                   for m in working.sent)  # fmt: skip
        assert lines(owner_sql, tid) == [("weekly_review", "sent", e) for e in everyone]
        # A retry of the job, later that Monday: nothing more.
        assert await jobs.weekly(tid) == 0
        # The switch goes off during the day (a deploy): the digest sees the week as sent.
        monkeypatch.setattr(get_settings(), "weekly_review", False)
        assert await jobs.weekly(tid) == 0
        monkeypatch.setattr(get_settings(), "weekly_review", True)
        assert len(working.sent) == 3

        # A send that stopped between the claim and Postmark is never repeated (at most once).
        late_email, _ = await member(client, login, owner_sql, tenant, "member")
        owner_sql(
            "INSERT INTO notification (id, tenant_id, kind, dedupe_key, recipients, subject, "
            "status) VALUES (gen_random_uuid(), %s, 'weekly_review', %s, %s, 's', 'sending')",
            tid,
            digest.dedupe_key(WEEK, late_email),
            [late_email],
        )
        assert await send(tid, MONDAY + timedelta(hours=2)) == 0

        # The next Monday the digest goes out first (switch off), then the switch turns on.
        for i in range(7):
            cost(owner_sql, tenant, connection, WEEK + timedelta(days=8 + i), 20)
        next_monday = MONDAY + timedelta(days=7)
        monkeypatch.setattr(get_settings(), "weekly_review", False)
        at(monkeypatch, next_monday)
        assert await jobs.weekly(tid) == 4
        monkeypatch.setattr(get_settings(), "weekly_review", True)
        assert await jobs.weekly(tid) == 0
        assert [m.tag for m in working.sent[3:]] == ["weekly-digest"] * 4
    finally:
        set_mailer(None)


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac1_a_job_that_read_the_log_before_another_claimed_sends_nothing(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    monkeypatch,
) -> None:
    """Two runs of the job at once both find nobody served yet; the claim keeps it to one email:
    a line already sent or being sent is not claimed again, only a failed one."""
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, MONDAY)
    assert await send(tid) == 1
    # The second run read the email log before the first run's claim was committed.
    monkeypatch.setattr(review, "DONE", text("SELECT NULL AS dedupe_key WHERE false"))
    assert await send(tid, MONDAY + timedelta(minutes=5)) == 0
    owner_sql("UPDATE notification SET status = 'sending' WHERE tenant_id = %s", tid)
    assert await send(tid, MONDAY + timedelta(minutes=10)) == 0
    assert len(outbox.sent) == 1
    assert [s for _, s, _ in lines(owner_sql, tid)] == ["sending"]


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac1_the_week_is_the_workspaces_own_in_utc_minus_five(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'America/Bogota' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    # Monday 02:00 UTC is Sunday 21:00 there: not yet; Tuesday 04:30 UTC is still Monday there.
    assert await send(tid, datetime(2026, 10, 26, 2, 0, tzinfo=UTC)) == 0
    assert await send(tid, datetime(2026, 10, 27, 4, 30, tzinfo=UTC)) == 1
    assert outbox.sent[0].text.startswith("Weekly review for Acme Pay: 19 Oct to 25 Oct 2026")
    assert await send(tid, datetime(2026, 10, 27, 5, 0, tzinfo=UTC)) == 0


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac2_cur_ac5_one_page_on_complete_days_in_each_readers_currency(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    monkeypatch,
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    me = (await client.get("/v1/me", headers=admin)).json()
    # The week before 10 a day; last week 20 a day to Saturday, Sunday's bill still filling
    # (the newest day): it is not counted, nor the Sunday before; tax is left out.
    for i in range(7):
        cost(owner_sql, tenant, connection, WEEK - timedelta(days=7 - i), 10)
    for i in range(6):
        cost(owner_sql, tenant, connection, WEEK + timedelta(days=i), 20)
    cost(owner_sql, tenant, connection, WEEK + timedelta(days=6), 3)
    cost(owner_sql, tenant, connection, WEEK + timedelta(days=1), 30, category="Tax")
    viewer_email, viewer = await member(client, login, owner_sql, tenant, "viewer")
    assert (await client.patch("/v1/me", json={"currency": "GBP"}, headers=viewer)).is_success
    october = {date(2026, 10, 1) + timedelta(days=i): 0.5 for i in range(27)}
    gbp_rates(owner_sql, me["id"], october)

    assert await send(tid) == 2
    mail = next(m for m in outbox.sent if m.to == [me["email"].lower()])
    text_ = mail.text
    assert text_.startswith("Weekly review for Acme Pay: 19 Oct to 25 Oct 2026\n" + words.INTRO)
    assert (
        "- Spent USD 120.00 from Mon 19 Oct to Sat 24 Oct, against USD 60.00 on the same days "
        "the week before." in text_
    )
    assert "- That is USD 60.00 more (+100%)." in text_
    assert "- Bills from Sun 25 Oct are not complete yet, so they are not counted." in text_
    assert f"- {words.SPEND_NO_TAX}" in text_
    assert "- October 2026 is likely to end at about USD " in text_
    assert "counting complete days of bills up to Sat 24 Oct." in text_
    # The budget alert check is off for this deployment: "not checked", never missing or fine.
    assert f"{words.GUARDRAIL_TITLE}\n- {words.GUARDRAIL_OFF}" in text_
    assert f"- {words.CREDITS_NONE}" in text_
    assert f"- {words.ACTIONS_NONE}" in text_
    assert "Amounts in USD, as billed." in text_
    # One page: a heading, a section per part, readable link text (WCAG 2.2 2.4.4, 2.4.6).
    html_ = mail.html
    assert html_.startswith("<h1>Weekly review for Acme Pay: 19 Oct to 25 Oct 2026</h1>")
    assert html_.count("<h2>") == 6  # spend, forecast, alerts, credits, actions, words
    assert ">click here<" not in html_.lower()
    # CUR AC5: the GBP reader's amounts, each day at its own rate.
    theirs = next(m for m in outbox.sent if m.to == [viewer_email]).text
    assert "Spent GBP 60.00 from Mon 19 Oct to Sat 24 Oct, against GBP 30.00" in theirs
    assert "Amounts in GBP at the official rate, rates as of " in theirs
    assert "USD 120" not in theirs

    # With the check on and a working AWS connection not read yet: not checked, and why.
    monkeypatch.setattr(get_settings(), "guardrail_check", True)
    owner_sql("UPDATE cloud_connection SET status = 'healthy' WHERE id = %s", connection)
    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-10-26", headers=admin)
    assert r.status_code == 200
    alerts = next(s for s in r.json()["sections"] if s["title"] == words.GUARDRAIL_TITLE)
    assert alerts["lines"][0] == (
        f"AWS account {ACCOUNT}: not checked. Cloudoptics hasn't read this account's budgets yet."
    )
    assert not re.search(r"\b(?:missing|fine)\b", json.dumps(r.json()), re.IGNORECASE)


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac2_ac3_ac4_five_ranked_actions_with_owner_saving_risk_and_steps(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    found = MONDAY - timedelta(days=3)
    # Priority is the saving here (the helper); kinds (rules) R1 to R4.
    recs = {
        name: recommendation(owner_sql, tenant, f"Delete volume {name}", saving, found)
        for name, saving in [("a", 40), ("b", 30), ("c", 25), ("d", 22), ("e", 18), ("f", 10),
                             ("alt", 50), ("free", 0), ("done", 60)]
    }  # fmt: skip
    for name, rule in [("b", "R2"), ("c", "R2"), ("d", "R3"), ("f", "R4")]:
        owner_sql("UPDATE recommendation SET rule_id = %s WHERE id = %s", rule, recs[name])
    # An alternative to "a" (the same resource counted once), nothing saved, already done.
    owner_sql("UPDATE recommendation SET primary_of = %s WHERE id = %s", recs["a"], recs["alt"])
    owner_sql("UPDATE recommendation SET status = 'done' WHERE id = %s", recs["done"])
    fix = {
        "console": {
            "url": "https://console.aws.amazon.com/ec2/home#Volumes:",
            "steps": ["Open the volume in the AWS console.", "Choose Actions, then Delete."],
        },
        "steps": ["aws ec2 delete-volume --volume-id vol-1"],
    }
    owner_sql("UPDATE recommendation SET fix = %s WHERE id = %s", json.dumps(fix), recs["a"])
    owner_sql(
        "UPDATE recommendation SET fix = %s WHERE id = %s",
        json.dumps({"steps": ["aws ec2 delete-volume --volume-id vol-2"]}),
        recs["b"],
    )
    me = (await client.get("/v1/me", headers=admin)).json()
    r = await client.patch(
        f"/v1/tenants/{tid}/recommendations/{recs['a']}",
        json={"assigneeId": me["id"]},
        headers=admin,
    )
    assert r.status_code == 200

    # Before the email, the page shows the ranking now and stores nothing (a view decides
    # nothing).
    page = f"/v1/tenants/{tid}/review?today=2026-10-26"
    r = await client.get(page, headers=admin)
    order = [recs[n] for n in ("a", "b", "c", "d", "e")]
    assert [a["id"] for a in r.json()["actions"]] == order
    assert owner_sql("SELECT count(*) FROM weekly_review WHERE tenant_id = %s", tid) == [(0,)]

    assert await send(tid) == 1
    text_ = outbox.sent[0].text
    assert "5 things to do this week" in text_ and "Delete volume f" not in text_
    # AC3: the saving, the risk with whether it can be undone, the owner and the exact steps.
    first = text_[text_.index("1. Delete volume a") : text_.index("2. Delete volume b")]
    assert "   Saves about USD 40.00 a month." in first
    assert f"   Risk: low. {words.UNDO['with_snapshot']}" in first
    assert "   Owner: Test User." in first
    assert (
        "     1) Open the volume in the AWS console.\n     2) Choose Actions, then Delete." in first
    )
    assert "Open it in the console: https://console.aws.amazon.com/ec2/home#Volumes:" in first
    second = text_[text_.index("2. Delete volume b") : text_.index("3. Delete volume c")]
    assert words.OWNER_NONE in second
    assert "1) Run this command: aws ec2 delete-volume --volume-id vol-2" in second
    assert f"{words.LINK_CHOOSE_OWNER}: https://app.example/recommendations/" in second
    assert "Mark as done: https://app.example/review/act#" in first

    # AC4: "b" is not relevant (from the app); "c", the same kind, drops below "e" in the next
    # ranking, and "f" comes in. The week's five stay the ones emailed.
    r = await client.post(
        f"/v1/tenants/{tid}/review/actions/{recs['b']}",
        json={"action": "not_relevant"},
        headers=admin,
    )
    assert r.status_code == 204
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tid))
        ranked = await review.ranked(session)
    assert [str(i) for i in ranked] == [recs[n] for n in ("a", "d", "e", "c", "f")]
    r = await client.get(page, headers=admin)
    body = r.json()
    assert [a["id"] for a in body["actions"]] == order
    b = body["actions"][1]
    assert (b["state"], b["stateText"]) == ("not_relevant", words.STATE["not_relevant"])
    assert body["canAct"] is True and body["actionsTitle"] == "5 things to do this week"
    assert {"term": "Owner", "meaning": "the person who will make the change."} in body["words"]
    status_ = owner_sql("SELECT status FROM recommendation WHERE id = %s", recs["b"])
    assert status_ == [("dismissed",)]
    # The history and the audit log name the person, with the review as the reason.
    event = owner_sql(
        "SELECT e.actor_id::text, e.to_status, e.body FROM recommendation_event e "
        "WHERE e.recommendation_id = %s AND e.kind = 'status_changed'",
        recs["b"],
    )
    assert event == [(me["id"], "dismissed", words.REASON[("not_relevant", "app")])]
    audit = owner_sql(
        "SELECT actor_type, actor_id::text, after->>'reason' FROM audit_log WHERE tenant_id = %s "
        "AND action = 'recommendation.status_changed' AND target_id = %s",
        tid,
        recs["b"],
    )
    assert audit == [("user", me["id"], words.REASON[("not_relevant", "app")])]
    # Once it is no longer open, the action answers 409; a viewer can't act; done works.
    r = await client.post(
        f"/v1/tenants/{tid}/review/actions/{recs['b']}", json={"action": "done"}, headers=admin
    )
    assert r.status_code == 409
    _, viewer = await member(client, login, owner_sql, tenant, "viewer")
    r = await client.post(
        f"/v1/tenants/{tid}/review/actions/{recs['c']}", json={"action": "done"}, headers=viewer
    )
    assert r.status_code == 403
    r = await client.get(page, headers=viewer)
    assert r.json()["canAct"] is False
    r = await client.post(
        f"/v1/tenants/{tid}/review/actions/{recs['c']}", json={"action": "done"}, headers=admin
    )
    assert r.status_code == 204
    assert owner_sql("SELECT status FROM recommendation WHERE id = %s", recs["c"]) == [("done",)]
    r = await client.post(
        f"/v1/tenants/{tid}/review/actions/{uuid.uuid4()}", json={"action": "done"}, headers=admin
    )
    assert r.status_code == 404


async def test_rev_ac4_equal_priorities_keep_one_order(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, _, _ = await workspace(client, login, owner_sql)
    ids = [recommendation(owner_sql, tenant, f"Delete volume {i}", 10, MONDAY) for i in range(7)]
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant["id"]))
        assert await review.ranked(session) == sorted(uuid.UUID(i) for i in ids)[:5]


@pytest.mark.usefixtures("switched_on")
async def test_crd_ac4_the_review_carries_the_cut_list_from_90_days_out(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    bills(owner_sql, tenant, connection)
    body = {"amountUsd": 1000, "asOf": "2026-09-20", "expiresOn": "2027-06-30"}
    put = await client.put(f"/v1/tenants/{tid}/costs/credits/balance", json=body, headers=admin)
    assert put.is_success
    found = datetime(2026, 9, 20, tzinfo=UTC)
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, found)
    recommendation(owner_sql, tenant, "Delete volume old-logs", 25.5, found)
    monday = datetime(2026, 9, 28, 6, 30, tzinfo=UTC)
    assert await send(tid, monday) == 1
    text_ = outbox.sent[0].text
    assert "they run out around " in text_
    cut = text_[text_.index("Cut before the cliff") :]
    assert cut.startswith(
        "Cut before the cliff\n- Your credits end within 90 days. The 2 biggest savings we "
        "found, about USD 65.50 a month."
    )
    assert "- Delete volume build-cache: about USD 40.00 a month." in cut
    assert "- Delete volume old-logs: about USD 25.50 a month." in cut
    assert "<h2>Cut before the cliff</h2>" in outbox.sent[0].html
    # The app's review page has the same list.
    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-09-28", headers=admin)
    titles = [s["title"] for s in r.json()["sections"]]
    assert "Cut before the cliff" in titles

    # Further out than 90 days: no list.
    body = {"amountUsd": 5000, "asOf": "2026-09-20", "expiresOn": "2027-12-31"}
    put = await client.put(f"/v1/tenants/{tid}/costs/credits/balance", json=body, headers=admin)
    assert put.is_success
    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-09-28", headers=admin)
    assert "Cut before the cliff" not in [s["title"] for s in r.json()["sections"]]


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac2_no_bills_for_the_week_no_review(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, admin, _ = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    recommendation(owner_sql, tenant, "Delete volume build-cache", 40, MONDAY)
    assert await send(tid) == 0
    assert outbox.sent == []
    assert lines(owner_sql, tid) == []
    assert owner_sql("SELECT count(*) FROM weekly_review WHERE tenant_id = %s", tid) == [(0,)]
    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-10-26", headers=admin)
    assert r.status_code == 404
    assert (await client.get(f"/v1/tenants/{tid}", headers=admin)).json()["weeklyReview"] is True


# Sending: one person at a time, and an unknown outcome is never sent again (ADR-038 §1) ---


class StopsOnFirstSend(Outbox):
    """The worker is stopped (a deploy's SIGTERM past its grace period, an out-of-memory kill,
    a cancelled job) while Postmark is called for the first person."""

    async def send(self, email: Email) -> None:
        raise asyncio.CancelledError


class AcceptedThenSlow(Outbox):
    """Postmark accepts the email, then its answer comes after our time limit."""

    async def send(self, email: Email) -> None:
        self.sent.append(email)
        await asyncio.sleep(1.0)


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac1_a_worker_stopped_mid_send_loses_one_email_and_says_so(
    client: AsyncClient, login, owner_sql, caplog
) -> None:
    caplog.set_level(logging.INFO)
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    await member(client, login, owner_sql, tenant, "member")
    await member(client, login, owner_sql, tenant, "member")
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume one", 40, MONDAY)
    set_mailer(StopsOnFirstSend())
    try:
        with pytest.raises(asyncio.CancelledError):
            await send(tid)
        # Only the line of the email in flight was claimed: its outcome is unknown.
        assert [s for _, s, _ in lines(owner_sql, tid)] == ["sending"]
        box = Outbox()
        set_mailer(box)
        # The next hourly run sends the other two, and not the one in doubt.
        assert await send(tid, MONDAY + timedelta(hours=1)) == 2
        [(doubt,)] = owner_sql(
            "SELECT recipients[1] FROM notification WHERE tenant_id = %s AND status = 'sending'",
            tid,
        )
        assert len(box.sent) == 2 and doubt not in {m.to[0] for m in box.sent}
        assert sorted(s for _, s, _ in lines(owner_sql, tid)) == ["sending", "sent", "sent"]
        # A line being sent for a few seconds is not stuck: no warning yet.
        assert stuck_warnings(caplog) == []
        # Past ``STUCK_AFTER``, each run says so, with the count and the workspace only.
        owner_sql(
            "UPDATE notification SET created_at = created_at - interval '20 minutes' "
            "WHERE tenant_id = %s AND status = 'sending'",
            tid,
        )
        assert await send(tid, MONDAY + timedelta(hours=2)) == 0
        assert len(box.sent) == 2
    finally:
        set_mailer(None)
    [warning] = stuck_warnings(caplog)
    assert tid in warning and "1 email" in warning and "2026-10-19" in warning
    assert "not sent again" in warning and "@" not in warning and doubt not in warning
    assert timedelta(minutes=15) == review.STUCK_AFTER


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac1_an_unknown_outcome_is_never_sent_again(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Our time limit passed after Postmark accepted the email: the line stays ``sending`` and
    the next run does not send it again (a second email would carry a second set of links)."""
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume one", 40, MONDAY)
    monkeypatch.setattr(email_mod, "SEND_TIMEOUT_S", 0.2)
    box = AcceptedThenSlow()
    set_mailer(box)
    try:
        assert await send(tid) == 0
        assert await send(tid, MONDAY + timedelta(hours=1)) == 0
    finally:
        set_mailer(None)
    assert len(box.sent) == 1
    assert owner_sql("SELECT status, error FROM notification WHERE tenant_id = %s", tid) == [
        ("sending", "outcome unknown: TimeoutError")
    ]
    assert owner_sql(
        "SELECT count(*) FROM review_link WHERE tenant_id = %s AND used_at IS NULL", tid
    ) == [(2,)]


def _answer(status: int, body: Any = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status)

    return handler


def _raises(exc: type[httpx.HTTPError]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("test", request=request)

    return handler


@pytest.mark.parametrize(
    ("handler", "outcome"),
    [
        (_answer(200, {"ErrorCode": 0, "Message": "OK", "MessageID": "m"}), "sent"),
        # Postmark's documented refusals (API overview, HTTP response codes): not accepted.
        (_answer(401, {"ErrorCode": 10, "Message": "No token"}), "failed"),
        (_answer(404, {"ErrorCode": 0, "Message": "Not found"}), "failed"),
        (_answer(413), "failed"),
        (_answer(415), "failed"),
        (_answer(422, {"ErrorCode": 406, "Message": "Inactive recipient"}), "failed"),
        (_answer(422, {"ErrorCode": 300, "Message": "Invalid email request"}), "failed"),
        (_answer(429), "failed"),
        # 503 with the documented body: "The Postmark API is offline for maintenance".
        (_answer(503, {"ErrorCode": 100, "Message": "Maintenance"}), "failed"),
        # 500: "In most cases the message is lost": so not always. Unknown.
        (_answer(500, {"ErrorCode": 101, "Message": "Error"}), "unknown"),
        (_answer(500), "unknown"),
        (_answer(502), "unknown"),
        (_answer(503), "unknown"),  # a 503 without Postmark's maintenance answer
        (_answer(504), "unknown"),
        (_answer(400), "unknown"),  # not a status Postmark documents
        # No connection was made, so no byte of the request was sent.
        (_raises(httpx.ConnectError), "failed"),
        (_raises(httpx.ConnectTimeout), "failed"),
        (_raises(httpx.PoolTimeout), "failed"),
        # The request may have been written and read: unknown.
        (_raises(httpx.ReadTimeout), "unknown"),
        (_raises(httpx.ReadError), "unknown"),
        (_raises(httpx.WriteTimeout), "unknown"),
        (_raises(httpx.WriteError), "unknown"),
        (_raises(httpx.RemoteProtocolError), "unknown"),
    ],
)
async def test_rev_ac1_postmark_answers_are_sent_refused_or_unknown(
    handler: Any, outcome: str
) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    set_mailer(PostmarkMailer("token", "from@example.com", client))
    email = Email(["to@example.com"], "s", "t", "<p>t</p>", tag="weekly-review")
    try:
        got, error = await email_mod.attempt(email, what="weekly review", ref="test")
        # Every other email keeps its yes-or-no: any failure is "failed" (and tried again).
        legacy, _ = await email_mod.deliver(email, what="weekly review", ref="test")
    finally:
        set_mailer(None)
        await client.aclose()
    assert got == outcome, error
    assert legacy == ("sent" if outcome == "sent" else "failed")
    assert (error is None) == (outcome == "sent")


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac1_two_workers_at_once_send_one_email_each(
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """Four runs of the job read the email log, then wait for each other before ranking and
    claiming: three people get one email each, and the week's actions are stored once."""
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    await member(client, login, owner_sql, tenant, "member")
    await member(client, login, owner_sql, tenant, "viewer")
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume one", 40, MONDAY)
    barrier(monkeypatch, review, "selection", n=4)

    class Slow(Outbox):
        async def send(self, email: Email) -> None:
            await asyncio.sleep(0.3)
            await super().send(email)

    box = Slow()
    set_mailer(box)
    try:
        counts = await asyncio.gather(*(send(tid) for _ in range(4)))
    finally:
        set_mailer(None)
    assert sum(counts) == 3, counts
    assert len(box.sent) == 3 and len({m.to[0] for m in box.sent}) == 3
    assert owner_sql("SELECT count(*) FROM weekly_review WHERE tenant_id = %s", tid) == [(1,)]


# Completeness per connection (S1) and the page read mid-week (S4) ----------------------------


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac2_an_account_whose_bills_stopped_is_named_and_the_others_counted(
    client: AsyncClient, login, owner_sql
) -> None:
    """One account's bills stop (still connected): the others' complete week is shown, the
    forecast is dated by them, and one line names the account and its newest bill day. A
    disconnected account is neither named nor holds anything back; its bills still count."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)  # 70, then 140, then Mon 26 Oct still filling
    stopped = await second_connection(client, tid, admin, "999988887777")
    for i in range(8):  # 5 a day from Mon 12 Oct to Mon 19 Oct, then nothing
        cost(owner_sql, tenant, stopped, WEEK - timedelta(days=7 - i), 5, account="999988887777")
    gone = await second_connection(client, tid, admin, "444455556666")
    cost(owner_sql, tenant, gone, WEEK - timedelta(days=6), 3, account="444455556666")
    owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", gone)

    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-10-26", headers=admin)
    assert r.status_code == 200, r.text
    lines_ = {s["title"]: s["lines"] for s in r.json()["sections"]}
    assert lines_[words.SPEND_TITLE] == [
        "Spent USD 140.00 last week, against USD 73.00 the week before.",
        "That is USD 67.00 more (+92%).",
        "AWS account 999988887777 has no bills after Mon 19 Oct, so its spend is left out of "
        "both weeks.",
        words.SPEND_NO_TAX,
    ]
    assert lines_[words.FORECAST_TITLE][0].endswith(
        "counting complete days of bills up to Sun 25 Oct."
    )
    assert "444455556666" not in r.text


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac2_two_accounts_a_day_apart_count_to_the_earlier_ones_complete_day(
    client: AsyncClient, login, owner_sql
) -> None:
    """A second account whose bills come a day later is not late (``LATE_AFTER``): both count,
    up to the day before the earlier of their newest days, and no account is named."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)  # newest Mon 26 Oct
    slower = await second_connection(client, tid, admin, "999988887777")
    for i in range(14):  # 1 a day from Mon 12 Oct to Sun 25 Oct, its newest (still filling)
        cost(owner_sql, tenant, slower, WEEK - timedelta(days=7 - i), 1, account="999988887777")
    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-10-26", headers=admin)
    assert r.status_code == 200, r.text
    spend = next(s["lines"] for s in r.json()["sections"] if s["title"] == words.SPEND_TITLE)
    assert spend == [
        "Spent USD 126.00 from Mon 19 Oct to Sat 24 Oct, against USD 66.00 on the same days the "
        "week before.",
        "That is USD 60.00 more (+91%).",
        "Bills from Sun 25 Oct are not complete yet, so they are not counted.",
        words.SPEND_NO_TAX,
    ]


@pytest.mark.usefixtures("switched_on")
async def test_rev_ac2_read_mid_week_the_page_counts_last_week_only(
    client: AsyncClient, login, owner_sql
) -> None:
    """On a Wednesday, with bills into the new week, the page is still last week's: Monday and
    Tuesday of this week are not added to it."""
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    cost(owner_sql, tenant, connection, WEEK + timedelta(days=8), 20)  # Tue 27 Oct
    cost(owner_sql, tenant, connection, WEEK + timedelta(days=9), 5)  # Wed 28 Oct, filling
    r = await client.get(f"/v1/tenants/{tid}/review?today=2026-10-28", headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["heading"] == "Weekly review for Acme Pay: 19 Oct to 25 Oct 2026"
    spend = next(s["lines"] for s in body["sections"] if s["title"] == words.SPEND_TITLE)
    assert spend == [
        "Spent USD 140.00 last week, against USD 70.00 the week before.",
        "That is USD 70.00 more (+100%).",
        words.SPEND_NO_TAX,
    ]


# Old links go on a schedule, whether or not the review is on --------------------------------


async def test_rev_ac4_links_30_days_past_their_expiry_are_deleted_daily(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(get_settings(), "weekly_review", True)
    monkeypatch.setattr(get_settings(), "app_url", "https://app.example")
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    for n in ("one", "two", "three"):
        recommendation(owner_sql, tenant, f"Delete volume {n}", 40, MONDAY)
    assert await send(tid) == 1
    ids = [str(i) for (i,) in owner_sql(
        "SELECT id FROM review_link WHERE tenant_id = %s ORDER BY id", tid)]  # fmt: skip
    assert len(ids) == 6
    # One link expired 31 days ago, one a day ago (it still answers "expired"); four live.
    for link, days in ((ids[0], 31), (ids[1], 1)):
        owner_sql(
            "UPDATE review_link SET expires_at = now() - make_interval(days => %s), "
            "created_at = now() - make_interval(days => %s) WHERE id = %s",
            days,
            days + 7,
            link,
        )
    # The switch goes off again: the clean-up still runs.
    monkeypatch.setattr(get_settings(), "weekly_review", False)
    assert await jobs.expire_review_links(0) == 1
    left = [str(i) for (i,) in owner_sql(
        "SELECT id FROM review_link WHERE tenant_id = %s ORDER BY id", tid)]  # fmt: skip
    assert left == ids[1:]
    assert await jobs.expire_review_links(0) == 0
    periodic = get_job_app().periodic_registry.periodic_tasks.values()
    task = next(p for p in periodic if p.task.name.endswith("review_link.expire"))
    assert task.cron == "33 3 * * *" and task.task.queueing_lock == "review_link.expire"
