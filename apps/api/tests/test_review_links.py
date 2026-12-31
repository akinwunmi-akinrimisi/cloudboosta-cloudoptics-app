"""PRD v2 REV AC4: Done and Not relevant from the weekly review email (ADR-038 §5).

A link opens a page that asks; only its button changes anything, with a POST (mail scanners
open links: Microsoft Safe Links, RFC 8058 §1). The secret is in the URL's fragment, so no
request line carries it. A link is one person's, for one recommendation and one action; it
works once, for 7 days, while its person is still an admin or member, and only while the
recommendation is as the email said. Every refusal reads the same. The change is recorded as
the person who made it. No log line carries a token or an email address.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import uuid
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from test_budgets import workspace
from test_digest import member, recommendation
from test_invites import Outbox, outbox  # noqa: F401 (fixture)
from test_review import MONDAY, barrier, switched_on, two_weeks  # noqa: F401 (fixture)

from cloudoptics.notifications.email import set_mailer
from cloudoptics.reporting import review, review_links
from cloudoptics.reporting import review_words as words

pytestmark = pytest.mark.usefixtures("switched_on")

CHECK, USE = "/v1/review-link/check", "/v1/review-link/use"
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
LINK = re.compile(r"(Mark as done|Not relevant): https://app\.example/review/act#([\w-]+)")


def links(text_: str) -> dict[str, list[str]]:
    """Each action's tokens in the email's text, by the link's words."""
    found: dict[str, list[str]] = {"Mark as done": [], "Not relevant": []}
    for label, token in LINK.findall(text_):
        found[label].append(token)
    return found


async def setup(client: AsyncClient, login, owner_sql, outbox: Outbox) -> dict[str, Any]:  # type: ignore[no-untyped-def]  # noqa: F811
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    recs = [
        recommendation(owner_sql, tenant, f"Delete volume {n}", s, MONDAY)
        for n, s in (("one", 40), ("two", 30), ("three", 20))
    ]
    member_email, member_headers = await member(client, login, owner_sql, tenant, "member")
    viewer_email, _ = await member(client, login, owner_sql, tenant, "viewer")
    assert await review.send_due(uuid.UUID(tid), MONDAY) == 3
    mail = {m.to[0]: m for m in outbox.sent}
    me = (await client.get("/v1/me", headers=member_headers)).json()
    return {
        "tid": tid,
        "admin": admin,
        "recs": recs,
        "member_id": me["id"],
        "member_email": member_email,
        "member": links(mail[member_email].text),
        "member_html": mail[member_email].html,
        "viewer": links(mail[viewer_email].text),
        "viewer_text": mail[viewer_email].text,
    }


def status(owner_sql, rec: str) -> str:  # type: ignore[no-untyped-def]
    return str(owner_sql("SELECT status FROM recommendation WHERE id = %s", rec)[0][0])


def swap(token: str, *, tenant: uuid.UUID | None = None, link_from: str | None = None) -> str:
    """A token with another workspace's id, or another link's id, and its own secret."""
    raw = base64.urlsafe_b64decode(token + "==")
    if tenant is not None:
        raw = tenant.bytes + raw[16:]
    if link_from is not None:
        raw = raw[:16] + base64.urlsafe_b64decode(link_from + "==")[16:32] + raw[32:]
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


async def test_rev_ac4_a_link_asks_first_and_its_button_works_once_as_its_person(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    caplog,
) -> None:
    caplog.set_level(logging.DEBUG)
    s = await setup(client, login, owner_sql, outbox)
    done, not_relevant = s["member"]["Mark as done"], s["member"]["Not relevant"]
    assert len(done) == len(not_relevant) == 3  # one of each per open action
    # The secret is in the fragment: no request line or access log carries it.
    assert all(len(t) == review_links.TOKEN_LENGTH for t in done + not_relevant)
    assert f'href="https://app.example/review/act#{done[0]}"' in s["member_html"]
    # Viewers can't change recommendations: no links, and the email says who can.
    assert s["viewer"] == {"Mark as done": [], "Not relevant": []}
    assert words.VIEWER_NOTE in s["viewer_text"]

    # Opening the page changes nothing, however often (a scanner opening the link).
    for _ in range(3):
        r = await client.post(CHECK, json={"token": done[0]})
        assert r.status_code == 200
        assert r.json() == {
            "state": "ready",
            "heading": "Mark it as done?",
            "message": "“Delete volume one” in Acme Pay. This link works once, for you only.",
            "button": "Mark as done",
        }
    # A GET of the action does nothing either (only a POST can change anything).
    assert (await client.get(USE)).status_code == 405
    assert (await client.get(CHECK)).status_code == 405
    assert status(owner_sql, s["recs"][0]) == "new"
    assert owner_sql("SELECT count(*) FROM review_link WHERE used_at IS NOT NULL "
                     "AND tenant_id = %s", s["tid"]) == [(0,)]  # fmt: skip
    # Each link works for 7 days (ADR-038 §5): one figure, kept in ``LINK_DAYS``.
    assert owner_sql("SELECT DISTINCT expires_at - created_at FROM review_link "
                     "WHERE tenant_id = %s", s["tid"]) == [(timedelta(days=7),)]  # fmt: skip

    r = await client.post(USE, json={"token": done[0]})
    assert r.json()["state"] == "done" and r.json()["heading"] == "Marked as done"
    assert words.VERIFY in r.json()["message"] and r.json()["button"] is None
    assert status(owner_sql, s["recs"][0]) == "done"
    # Recorded as the member who clicked, with the email as the reason; no session given.
    assert "set-cookie" not in r.headers and "token" not in r.text.lower()
    audit = owner_sql(
        "SELECT actor_type, actor_id::text, after->>'status', after->>'reason' FROM audit_log "
        "WHERE tenant_id = %s AND target_id = %s",
        s["tid"],
        s["recs"][0],
    )
    assert audit == [("user", s["member_id"], "done", words.REASON[("done", "email")])]
    event = owner_sql(
        "SELECT actor_id::text, body FROM recommendation_event WHERE recommendation_id = %s",
        s["recs"][0],
    )
    assert event == [(s["member_id"], words.REASON[("done", "email")])]

    # Once: used again, it says so; the other action's link for it finds it changed.
    r = await client.post(USE, json={"token": done[0]})
    assert r.json()["state"] == "used"
    r = await client.post(USE, json={"token": not_relevant[0]})
    assert r.json()["state"] == "changed"
    assert status(owner_sql, s["recs"][0]) == "done"

    # Not relevant: the existing "dismissed", with the reason kept.
    r = await client.post(USE, json={"token": not_relevant[1]})
    assert r.json()["state"] == "not_relevant"
    assert status(owner_sql, s["recs"][1]) == "dismissed"

    # A change made in the app after the email: the link changes nothing more.
    r = await client.patch(
        f"/v1/tenants/{s['tid']}/recommendations/{s['recs'][2]}",
        json={"status": "in_progress"},
        headers=s["admin"],
    )
    assert r.status_code == 200
    r = await client.post(USE, json={"token": done[2]})
    assert r.json()["state"] == "changed"
    assert status(owner_sql, s["recs"][2]) == "in_progress"

    # No log line carries a token or an email address.
    logged = "\n".join(r.getMessage() for r in caplog.records)
    leaks = [f"{r.name}: {r.getMessage()[:300]}" for r in caplog.records
             if any(t in r.getMessage() for t in done + not_relevant)]  # fmt: skip
    assert leaks == []
    assert "@" not in logged


async def test_rev_ac4_refused_links_change_nothing(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    s = await setup(client, login, owner_sql, outbox)
    done, not_relevant = s["member"]["Mark as done"], s["member"]["Not relevant"]
    other, *_ = await workspace(client, login, owner_sql)
    refused = review_links.page("refused")
    tampered = done[0][:10] + ("A" if done[0][10] != "A" else "B") + done[0][11:]
    # The last character carries 4 unused bits: another spelling of the same bytes.
    respelled = done[0][:-1] + ALPHABET[ALPHABET.index(done[0][-1]) + 1]
    assert base64.urlsafe_b64decode(respelled + "==") == base64.urlsafe_b64decode(done[0] + "==")
    for token in [
        tampered,
        respelled,
        done[0][:-1],
        done[0] + "A",
        "",
        swap(done[0], tenant=uuid.UUID(other["id"])),  # another workspace
        swap(not_relevant[1], link_from=done[1]),  # another action's secret
        swap(done[1], link_from=done[2]),  # another recommendation's
    ]:
        r = await client.post(USE, json={"token": token})
        assert r.status_code == 200, token
        assert r.json() == {
            "state": "refused",
            "heading": refused.heading,
            "message": refused.message,
            "button": None,
        }, token
    assert (await client.post(USE, json={"token": "x" * 201})).status_code == 422
    assert [status(owner_sql, rec) for rec in s["recs"]] == ["new", "new", "new"]

    # Expired: 7 days.
    owner_sql(
        "UPDATE review_link SET created_at = now() - interval '8 days', "
        "expires_at = now() - interval '1 day' WHERE tenant_id = %s",
        s["tid"],
    )
    assert (await client.post(USE, json={"token": done[0]})).json()["state"] == "expired"
    expired = (await client.post(CHECK, json={"token": done[0]})).json()
    assert expired["state"] == "expired"
    assert expired["message"] == (
        "Links in a weekly review work for 7 days. Mark it in Cloudoptics instead."
    )
    owner_sql(
        "UPDATE review_link SET created_at = now(), expires_at = now() + interval '7 days' "
        "WHERE tenant_id = %s",
        s["tid"],
    )
    # The workspace now requires multi-factor sign-in, which a link can't ask for.
    owner_sql("UPDATE tenant SET mfa_required = true WHERE id = %s", s["tid"])
    assert (await client.post(USE, json={"token": done[0]})).json()["state"] == "refused"
    owner_sql("UPDATE tenant SET mfa_required = false WHERE id = %s", s["tid"])
    # A member made a viewer, then removed: refused.
    owner_sql(
        "UPDATE membership SET role = 'viewer' WHERE tenant_id = %s AND user_id = %s",
        s["tid"],
        s["member_id"],
    )
    assert (await client.post(USE, json={"token": done[0]})).json()["state"] == "refused"
    owner_sql(
        "DELETE FROM membership WHERE tenant_id = %s AND user_id = %s", s["tid"], s["member_id"]
    )
    assert (await client.post(USE, json={"token": done[0]})).json()["state"] == "refused"
    assert (await client.post(CHECK, json={"token": done[0]})).json()["state"] == "refused"
    assert [status(owner_sql, rec) for rec in s["recs"]] == ["new", "new", "new"]
    assert owner_sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = %s "
        "AND action = 'recommendation.status_changed'",
        s["tid"],
    ) == [(0,)]


async def test_rev_ac4_a_used_link_whose_person_left_reads_as_refused(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    """Only a current admin or member learns that a link was used: once its person has left,
    a used link answers exactly as an unknown one."""
    s = await setup(client, login, owner_sql, outbox)
    token = s["member"]["Mark as done"][0]
    assert (await client.post(USE, json={"token": token})).json()["state"] == "done"
    assert (await client.post(CHECK, json={"token": token})).json()["state"] == "used"
    owner_sql(
        "DELETE FROM membership WHERE tenant_id = %s AND user_id = %s", s["tid"], s["member_id"]
    )
    refused = review_links.page("refused")
    for path in (CHECK, USE):
        assert (await client.post(path, json={"token": token})).json() == {
            "state": "refused",
            "heading": refused.heading,
            "message": refused.message,
            "button": None,
        }, path


def audits(owner_sql, tid: str, rec: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT after->>'status' FROM audit_log WHERE tenant_id = %s AND target_id = %s "
        "AND action = 'recommendation.status_changed'",
        tid,
        rec,
    )


async def test_rev_ac4_done_and_not_relevant_links_at_once_act_once(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    monkeypatch,
) -> None:
    """Both of one recommendation's links pressed at the same moment (held together in front of
    the change): one changes it, the other finds it changed. The recommendation's lock in
    ``review_links._find`` is what makes the second wait and see the first."""
    s = await setup(client, login, owner_sql, outbox)
    barrier(monkeypatch, review_links, "mark")
    done, not_relevant = s["member"]["Mark as done"][1], s["member"]["Not relevant"][1]
    a, b = await asyncio.gather(
        client.post(USE, json={"token": done}), client.post(USE, json={"token": not_relevant})
    )
    states = sorted([a.json()["state"], b.json()["state"]])
    assert states in (["changed", "done"], ["changed", "not_relevant"]), states
    assert len(audits(owner_sql, s["tid"], s["recs"][1])) == 1


async def test_rev_ac4_the_app_and_an_email_link_at_once_act_once(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    monkeypatch,
) -> None:
    s = await setup(client, login, owner_sql, outbox)
    barrier(monkeypatch, review_links, "mark")
    rec = s["recs"][2]
    app, link = await asyncio.gather(
        client.post(
            f"/v1/tenants/{s['tid']}/review/actions/{rec}",
            json={"action": "done"},
            headers=s["admin"],
        ),
        client.post(USE, json={"token": s["member"]["Not relevant"][2]}),
    )
    assert len(audits(owner_sql, s["tid"], rec)) == 1, (app.status_code, link.text)
    # Whichever came second was told: 409 in the app, "changed" from the link.
    assert (app.status_code, link.json()["state"]) in ((204, "changed"), (409, "not_relevant"))


async def test_rev_ac4_no_links_where_sign_in_needs_a_second_factor(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
) -> None:
    tenant, _, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql(
        "UPDATE tenant SET time_zone = 'Africa/Lagos', mfa_required = true WHERE id = %s", tid
    )
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume one", 40, MONDAY)
    assert await review.send_due(uuid.UUID(tid), MONDAY) == 1
    text_ = outbox.sent[0].text
    assert "/review/act#" not in text_
    assert f"{words.LINK_MARK_IN_APP}: https://app.example/review" in text_
    assert owner_sql("SELECT count(*) FROM review_link WHERE tenant_id = %s", tid) == [(0,)]


async def test_rev_ac4_logs_carry_no_address_when_sends_fail_or_only_log(
    client: AsyncClient, login, owner_sql, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    owner_sql("UPDATE tenant SET time_zone = 'Africa/Lagos' WHERE id = %s", tid)
    two_weeks(owner_sql, tenant, connection)
    recommendation(owner_sql, tenant, "Delete volume one", 40, MONDAY)
    me = (await client.get("/v1/me", headers=admin)).json()
    set_mailer(Outbox(fail=True))
    try:
        assert await review.send_due(uuid.UUID(tid), MONDAY) == 0
    finally:
        set_mailer(None)
    # No Postmark token here: the log mailer, which writes the tag and a count only.
    assert await review.send_due(uuid.UUID(tid), MONDAY + timedelta(hours=1)) == 1
    tokens = owner_sql("SELECT count(*) FROM review_link WHERE tenant_id = %s", tid)
    assert tokens == [(4,)]  # two sends, two links each
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "@" not in logged and me["email"].lower() not in logged.lower()
    assert "email not sent (no Postmark token): weekly-review to 1 recipients" in logged


@pytest.mark.parametrize("token", ["", "A" * 85, "A" * 87, "!" * 86, None, 42, "A" * 86 + "\n"])
def test_rev_ac4_only_a_token_this_module_made_parses(token: Any) -> None:
    assert review_links.parse(token) is None


def test_rev_ac4_a_token_round_trips() -> None:
    tenant, link, secret = uuid.uuid4(), uuid.uuid4(), bytes(range(32))
    token = review_links.make_token(tenant, link, secret)
    assert review_links.parse(token) == review_links.Parts(tenant, link, secret)
    assert review_links.url("https://app.example/", token) == (
        f"https://app.example/review/act#{token}"
    )


async def test_rev_ac4_the_clean_up_sees_and_deletes_expired_links_only(
    client: AsyncClient,
    login,
    owner_sql,
    outbox: Outbox,  # noqa: F811
    database: dict[str, str],
) -> None:
    """The daily clean-up runs without a workspace (``app.scheduler``, migration 0094): as the
    app's role it sees only links past their expiry, in every workspace, and even a DELETE with
    no WHERE removes only those. Without a scope it sees none."""
    one = await setup(client, login, owner_sql, outbox)
    ours = [str(i) for (i,) in owner_sql(
        "SELECT id FROM review_link WHERE tenant_id = %s ORDER BY id", one["tid"])]  # fmt: skip
    for link, days in ((ours[0], 31), (ours[1], 1)):
        owner_sql(
            "UPDATE review_link SET expires_at = now() - make_interval(days => %s), "
            "created_at = now() - make_interval(days => %s) WHERE id = %s",
            days,
            days + 7,
            link,
        )
    expired = owner_sql("SELECT count(*) FROM review_link WHERE expires_at < now()")[0][0]
    app_url = database["app"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(app_url) as conn:
        assert conn.execute("SELECT count(*) FROM review_link").fetchone() == (0,)
        conn.rollback()
        conn.execute("SELECT set_config('app.scheduler', 'on', true)")
        seen = {str(i) for (i,) in conn.execute("SELECT id FROM review_link").fetchall()}
        assert seen & set(ours) == {ours[0], ours[1]}
        assert len(seen) == expired
        assert conn.execute("DELETE FROM review_link").rowcount == expired
        conn.rollback()
    assert owner_sql("SELECT count(*) FROM review_link WHERE tenant_id = %s", one["tid"]) == [
        (len(ours),)
    ]
