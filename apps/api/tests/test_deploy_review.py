"""The Cloudboosta review gate and the staff review screen API (plan Task 27; S47, X5, FQ1).

- Staff routes are for platform admins with an MFA session; customers get 403.
- Every staff read and decision is written to the workspace's audit log, as support access is.
- An approval is tied to the review's ``decision_key``: a decision the latest report no longer
  supports is refused (409) and changes nothing; approving or rejecting queues the report again.
- A rejection stands under its key, whatever the review setting: the option isn't queued again
  or shown until its key changes.

The capture ``apps/web/src/api/__fixtures__/deploy.reviews.json`` is written here.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from test_analytics import staff_email  # noqa: F401 - pytest fixture
from test_costmap_routes import as_role
from test_deploy_plan import plan_of
from test_deploy_routes_done import _write
from test_deploy_routes_read import (
    FARGATE,
    NUMBERS,
    app_with_report,
    assert_no_figures,
    option_of,
    path,
    recommend,
    reviews_off,
    row_of,
    web_workload,
    write_report,
)
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import deploy_jobs
from cloudoptics.costmap.deploy.plan import Plan
from cloudoptics.costmap.deploy.types import DeployContext, Range
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.report.copy import REJECTED_LABEL, REVIEWED_LABEL
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the CloudWatch fixture, used by name

REVIEWS = "/v1/admin/costmap/reviews"


def reviews(owner_sql, group: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT id, status, decided_by_email, note FROM map_review WHERE group_id = %s "
        "ORDER BY created_at, id",
        group,
    )


TENANT_AUDITS = (
    "SELECT actor_type, actor_id, target_id, before, after FROM audit_log WHERE tenant_id = %s "
    "AND action = %s ORDER BY id"
)
PLATFORM_AUDITS = (
    "SELECT actor_type, actor_id, target_id, before, after FROM audit_log WHERE tenant_id IS NULL "
    "AND after->>'tenantId' = %s AND action = %s ORDER BY id"
)


def audits(owner_sql, tenant: str, action: str, *, platform: bool = False) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    """The workspace's chain, or with ``platform`` the platform chain's rows about it."""
    return owner_sql(PLATFORM_AUDITS if platform else TENANT_AUDITS, tenant, action)


def answered(contexts: list[DeployContext], **answers: str) -> list[DeployContext]:
    return [replace(c, answers=replace(c.answers, **answers)) for c in contexts]


async def queued_reports(monkeypatch) -> list[tuple[uuid.UUID, uuid.UUID]]:  # type: ignore[no-untyped-def]
    queued: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def record(tenant_id: uuid.UUID, group_id: uuid.UUID) -> None:
        queued.append((tenant_id, group_id))

    monkeypatch.setattr(deploy_jobs, "defer_report", record)
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    return queued


async def test_staff_routes_need_admin_and_mfa(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        [(rid, *_)] = reviews(owner_sql, group)
        calls = (
            ("GET", REVIEWS, None),
            ("GET", f"{REVIEWS}/{rid}", None),
            ("POST", f"{REVIEWS}/{rid}", {"decision": "approved"}),
        )
        for method, url, body in calls:
            # The workspace's own admin is a customer: never a reviewer.
            r = await client.request(method, url, headers=w.headers, json=body)
            assert r.status_code == 403, url
            r = await client.request(method, url, headers=await login(staff_email), json=body)
            assert (r.status_code, r.json()["code"]) == (401, "mfa_required"), url
            assert (await client.request(method, url, json=body)).status_code == 401
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["pending"]
        assert audits(owner_sql, w.tenant, "costmap.review_viewed") == []
    finally:
        clear(owner_sql, w)


async def test_staff_views_are_audited_in_the_tenant_log(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        staff = await login(staff_email, mfa=True)
        r = await client.get(REVIEWS, headers=staff)
        assert r.status_code == 200, r.text
        ids = {str(rid) for rid, *_ in reviews(owner_sql, group)}
        [row] = [x for x in r.json() if x["reviewId"] in ids]
        assert row["workloadId"] == web_workload(plan)
        assert (row["optionId"], row["variant"], row["itemId"]) == (
            "ecs_fargate",
            "x86_64",
            "ecs_fargate/x86_64",
        )
        assert row["workspaceName"] and row["optionTitle"] and row["workloadLabel"]
        [(_, _, _, _, listed)] = audits(owner_sql, w.tenant, "costmap.reviews_listed")
        assert listed["reviewIds"] == [row["reviewId"]]
        d = await client.get(f"{REVIEWS}/{row['reviewId']}", headers=staff)
        assert d.status_code == 200, d.text
        body = d.json()
        fargate = option_of(plan, FARGATE)
        assert fargate.saving is not None
        # Staff see every figure the customer can't yet.
        assert body["option"]["saving"]["p50"] == f"{fargate.saving.p50}"
        assert body["current"] is True and body["status"] == "pending"
        assert body["gate"]["status"] == "passed" and body["facts"] and body["narrative"]
        me = (await client.get("/v1/me", headers=staff)).json()["id"]
        for platform in (False, True):
            [(actor, actor_id, target, _, after)] = audits(
                owner_sql, w.tenant, "costmap.review_viewed", platform=platform
            )
            assert (actor, str(actor_id), target) == ("staff", me, row["reviewId"])
            assert after["workloadId"] == web_workload(plan)
        _write("deploy.reviews.json", {"list": [row], "detail": body}, {})
        assert (await client.get(f"{REVIEWS}/{uuid.uuid4()}", headers=staff)).status_code == 404
    finally:
        clear(owner_sql, w)


async def test_queue_hides_pending_rows_not_recommended_now(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        staff = await login(staff_email, mfa=True)
        # The next report lists ECS on Fargate (another option wins): the review stays live.
        listed = plan_of(contexts)
        await write_report(w.tenant, group, listed, contexts, at=DAY1 + timedelta(hours=2))
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["pending", "pending"]
        ids = {x["reviewId"] for x in (await client.get(REVIEWS, headers=staff)).json()}
        [(fargate_review, *_), _] = reviews(owner_sql, group)
        assert str(fargate_review) not in ids
        # Recommended again under the same key: it is back in the queue.
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=3))
        ids = {x["reviewId"] for x in (await client.get(REVIEWS, headers=staff)).json()}
        assert str(fargate_review) in ids
    finally:
        clear(owner_sql, w)


async def test_queue_needs_review_needed_now(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    """#192 review: the queue (and ``current``) needs the latest report to still ask for
    review; a report made with review off recommends under the same key but asks for none."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        staff = await login(staff_email, mfa=True)
        [(rid, *_)] = reviews(owner_sql, group)
        ids = {x["reviewId"] for x in (await client.get(REVIEWS, headers=staff)).json()}
        assert str(rid) in ids
        await write_report(
            w.tenant,
            group,
            reviews_off(plan),
            contexts,
            at=DAY1 + timedelta(hours=2),
            review_on=False,
        )
        assert reviews(owner_sql, group) == [(rid, "pending", None, None)]
        ids = {x["reviewId"] for x in (await client.get(REVIEWS, headers=staff)).json()}
        assert str(rid) not in ids
        d = await client.get(f"{REVIEWS}/{rid}", headers=staff)
        assert d.status_code == 200 and d.json()["current"] is False
    finally:
        clear(owner_sql, w)


async def test_approve_records_audits_and_requeues(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        queued = await queued_reports(monkeypatch)
        staff = await login(staff_email, mfa=True)
        [(rid, *_)] = reviews(owner_sql, group)
        r = await client.post(f"{REVIEWS}/{rid}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "approved"
        assert reviews(owner_sql, group) == [(rid, "approved", staff_email, None)]
        assert queued == [(uuid.UUID(w.tenant), uuid.UUID(group))]
        [(actor, _, target, before, after)] = audits(owner_sql, w.tenant, "costmap.review_decided")
        assert (actor, target, before) == ("staff", str(rid), {"status": "pending"})
        assert after["status"] == "approved" and after["itemId"] == "ecs_fargate/x86_64"
        # The workspace's row says what the customer now sees; no staff note in it.
        assert after["shown"] == REVIEWED_LABEL and "note" not in after
        [(*_, staff_after)] = audits(owner_sql, w.tenant, "costmap.review_decided", platform=True)
        assert (staff_after["shown"], staff_after["note"]) == (REVIEWED_LABEL, None)
        # Twice: refused, nothing changes.
        r = await client.post(
            f"{REVIEWS}/{rid}", headers=staff, json={"decision": "rejected", "note": "x"}
        )
        assert r.status_code == 409
        # The queued report shows the figures.
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        assert row_of(body, web_workload(plan), FARGATE)["review"] == "approved"
    finally:
        clear(owner_sql, w)


async def test_reject_needs_a_note_and_stands_under_its_key(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        queued = await queued_reports(monkeypatch)
        staff = await login(staff_email, mfa=True)
        [(rid, *_)] = reviews(owner_sql, group)
        for body in ({"decision": "rejected"}, {"decision": "rejected", "note": "  "}):
            r = await client.post(f"{REVIEWS}/{rid}", headers=staff, json=body)
            assert r.status_code == 422
        r = await client.post(
            f"{REVIEWS}/{rid}", headers=staff, json={"decision": "rejected", "note": "Too thin."}
        )
        assert r.status_code == 200, r.text
        assert reviews(owner_sql, group) == [(rid, "rejected", staff_email, "Too thin.")]
        # The report is queued again, so the customer reads the rejection (#192 follow-up);
        # deciding twice is refused and queues nothing more.
        assert queued == [(uuid.UUID(w.tenant), uuid.UUID(group))]
        r = await client.post(
            f"{REVIEWS}/{rid}", headers=staff, json={"decision": "rejected", "note": "Again."}
        )
        assert r.status_code == 409
        assert queued == [(uuid.UUID(w.tenant), uuid.UUID(group))]
        [(_, _, _, _, after)] = audits(owner_sql, w.tenant, "costmap.review_decided")
        # The workspace's chain records the decision and what the customer sees, never the
        # staff note: that is in the platform chain only.
        assert (after["status"], after["shown"]) == ("rejected", REJECTED_LABEL)
        assert after["itemId"] == "ecs_fargate/x86_64" and "Too thin." not in json.dumps(after)
        [(*_, staff_after)] = audits(owner_sql, w.tenant, "costmap.review_decided", platform=True)
        assert (staff_after["note"], staff_after["shown"]) == ("Too thin.", REJECTED_LABEL)
        # The next report under the same key queues nothing new. The customer reads that
        # Cloudboosta doesn't recommend it, with no figure: not a recommendation, not pending.
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["rejected"]
        # The stored pack (what Claude is sent) leaves it out: not "being checked".
        [(pack,)] = owner_sql(
            "SELECT pack::text FROM map_report WHERE group_id = %s AND status = 'ready' "
            "ORDER BY created_at DESC LIMIT 1",
            group,
        )
        assert "being_checked" not in pack
        wl = web_workload(plan)
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, wl, FARGATE)
        assert (row["review"], row["reason"]) == ("rejected", REJECTED_LABEL)
        assert all(row[k] is None for k in NUMBERS if k != "reason"), row
        detail = path(w.tenant, group, f"/options/{wl}/ecs_fargate?variant=x86_64")
        assert (await client.get(detail, headers=w.headers)).status_code == 404
        breakeven = path(w.tenant, group, f"/options/{wl}/ecs_fargate/break-even")
        assert (await client.get(breakeven, headers=w.headers)).status_code == 404
        rep = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert_no_figures(rep, option_of(plan, FARGATE))
        other_ways = rep["sections"]["otherWays"]
        assert "being checked" not in other_ways
        title = load_catalogue().options["ecs_fargate"].title
        assert f"to {title} and doesn't recommend it." in other_ways
        assert not any(s.startswith("why:") for s in rep["narrativeSource"])
        ids = {x["reviewId"] for x in (await client.get(REVIEWS, headers=staff)).json()}
        assert str(rid) not in ids
        # A new key (an answer changed) queues it again.
        changed = answered(contexts, busiest="weekend")
        await write_report(w.tenant, group, plan, changed, at=DAY1 + timedelta(hours=3))
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["rejected", "pending"]
    finally:
        clear(owner_sql, w)


LATEST_PACK = (
    "SELECT pack::text FROM map_report WHERE group_id = %s AND status = 'ready' "
    "ORDER BY created_at DESC LIMIT 1"
)


async def test_a_rejection_stands_with_review_off(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    """#192 follow-up (ADR-024, the review gate): a rejection stands under the option's key
    whatever the review setting. Rejected, then review is switched off: the next report still
    leaves the option out ("Not recommended after Cloudboosta's review", no figure, detail and
    break-even 404, not in the pack Claude is sent) and opens no review. A new key releases it,
    as with review on: shown with its figures (review off opens no review for it)."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        await queued_reports(monkeypatch)
        staff = await login(staff_email, mfa=True)
        [(rid, *_)] = reviews(owner_sql, group)
        r = await client.post(
            f"{REVIEWS}/{rid}", headers=staff, json={"decision": "rejected", "note": "Too thin."}
        )
        assert r.status_code == 200, r.text
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        off = reviews_off(plan)
        await write_report(
            w.tenant, group, off, contexts, at=DAY1 + timedelta(hours=2), review_on=False
        )
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["rejected"]
        [(pack,)] = owner_sql(LATEST_PACK, group)
        items = json.loads(pack)["items"]
        assert not any(
            (i.get("item_id"), i.get("status")) == ("ecs_fargate/x86_64", "recommended")
            for i in items.values()
        ), items
        wl, e = web_workload(plan), option_of(plan, FARGATE)
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, wl, FARGATE)
        assert (row["review"], row["reason"]) == ("rejected", REJECTED_LABEL)
        assert all(row[k] is None for k in NUMBERS if k != "reason"), row
        detail = path(w.tenant, group, f"/options/{wl}/ecs_fargate?variant=x86_64")
        breakeven = path(w.tenant, group, f"/options/{wl}/ecs_fargate/break-even")
        assert (await client.get(detail, headers=w.headers)).status_code == 404
        assert (await client.get(breakeven, headers=w.headers)).status_code == 404
        rep = (await client.get(path(w.tenant, group, "/report"), headers=w.headers)).json()
        assert_no_figures(rep, e)
        title = load_catalogue().options["ecs_fargate"].title
        assert f"to {title} and doesn't recommend it." in rep["sections"]["otherWays"]
        assert not any(s.startswith("why:") for s in rep["narrativeSource"])
        # A new key (an answer changed) releases it: shown, with no review opened.
        changed = answered(contexts, busiest="weekend")
        await write_report(
            w.tenant, group, off, changed, at=DAY1 + timedelta(hours=3), review_on=False
        )
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["rejected"]
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, wl, FARGATE)
        assert (row["review"], row["status"]) == (None, "recommended")
        assert row["saving"] is not None
        assert (await client.get(detail, headers=w.headers)).status_code == 200
        assert (await client.get(breakeven, headers=w.headers)).status_code == 200
    finally:
        clear(owner_sql, w)


async def test_approval_tied_to_decision_key(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        await queued_reports(monkeypatch)
        staff = await login(staff_email, mfa=True)
        wl = web_workload(plan)
        [(first, *_)] = reviews(owner_sql, group)
        r = await client.post(f"{REVIEWS}/{first}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 200
        at = DAY1 + timedelta(hours=2)
        # A report that differs only by a new day of history (the saving moves by 5%) keeps it.
        fargate = option_of(plan, FARGATE)
        assert fargate.saving is not None
        s, f = fargate.saving, Decimal("1.05")
        nudged = replace(fargate, saving=Range(s.p10 * f, s.p50 * f, s.p90 * f))
        day = _with(plan, nudged)
        await write_report(w.tenant, group, day, contexts, at=at)
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        assert row_of(body, wl, FARGATE)["review"] == "approved"
        # Q-A5 changes to "no": the planner blocks M24 (V-LOCAL-STATE). The approval doesn't
        # apply: the row is blocked, with no review, and nothing is shown as reviewed.
        no = answered(contexts, replaceable="no")
        await write_report(w.tenant, group, plan_of(no), no, at=at + timedelta(hours=1))
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        row = row_of(body, wl, FARGATE)
        assert (row["status"], row["review"]) == ("blocked", None)
        assert (
            "V-LOCAL-STATE"
            in owner_sql(
                "SELECT vetoes::text FROM map_option_eval WHERE report_id = (SELECT id FROM "
                "map_report WHERE group_id = %s AND status = 'ready' ORDER BY created_at DESC "
                "LIMIT 1) AND option_id = 'ecs_fargate' AND variant = 'x86_64'",
                group,
            )[0][0]
        )
        # Recommended again, under another answer: the old approval is superseded and doesn't
        # carry over; the option is being checked again.
        other = answered(contexts, busiest="weekend")
        await write_report(w.tenant, group, plan, other, at=at + timedelta(hours=2))
        assert [s for _, s, _, _ in reviews(owner_sql, group)] == ["superseded", "pending"]
        body = (await client.get(path(w.tenant, group, "/options"), headers=w.headers)).json()
        assert row_of(body, wl, FARGATE)["review"] == "pending"
    finally:
        clear(owner_sql, w)


async def test_stale_approval_is_refused(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, contexts, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        queued = await queued_reports(monkeypatch)
        staff = await login(staff_email, mfa=True)
        [(rid, *_)] = reviews(owner_sql, group)
        # The latest report lists the option (its key, which holds the status, moved): the
        # pending review stays live but an approval would rest on figures no longer shown.
        await write_report(
            w.tenant, group, plan_of(contexts), contexts, at=DAY1 + timedelta(hours=2)
        )
        r = await client.post(f"{REVIEWS}/{rid}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 409
        assert "changed after it was queued" in r.json()["title"]
        assert [s for i, s, _, _ in reviews(owner_sql, group) if i == rid] == ["pending"]
        assert audits(owner_sql, w.tenant, "costmap.review_decided") == []
        assert queued == []
        # A superseded review is refused the same way.
        await write_report(
            w.tenant,
            group,
            recommend(plan_of(contexts), FARGATE),
            answered(contexts, busiest="weekend"),
            at=DAY1 + timedelta(hours=3),
        )
        assert [s for i, s, _, _ in reviews(owner_sql, group) if i == rid] == ["superseded"]
        r = await client.post(f"{REVIEWS}/{rid}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 409
    finally:
        clear(owner_sql, w)


async def test_customer_member_cannot_reach_staff_routes(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, _ = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        member = await as_role(client, login, owner_sql, w.tenant, "member")
        [(rid, *_)] = reviews(owner_sql, group)
        for method, url in (("GET", REVIEWS), ("GET", f"{REVIEWS}/{rid}")):
            r = await client.request(method, url, headers=member)
            assert r.status_code == 403
    finally:
        clear(owner_sql, w)


def _with(plan: Plan, e: Any) -> Plan:
    return replace(
        plan,
        workloads=tuple(
            replace(
                wp,
                options=tuple(
                    e if (o.option_id, o.variant) == (e.option_id, e.variant) else o
                    for o in wp.options
                ),
            )
            for wp in plan.workloads
        ),
    )
