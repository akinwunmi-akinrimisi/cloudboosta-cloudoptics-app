"""Ask Cloudboosta to build this (plan Task 28; X6, FQ3, S48, AC8).

- A member asks for one plan item of the application's latest ready report (an option, by its
  ``plan_item_id``, or a tune move) that we advise: recommended or listed. An option still being
  checked by Cloudboosta may be asked for (the request records interest; plan Task 28).
- The request keeps the item's ``decision_key`` (0074 for options, 0077 for moves), so the report
  job marks it changed when the advice moves (``deploy_reviews`` step 2, #185).
- Only the stored plan's items (never the present setup's row), and never an option Cloudboosta
  rejected under its current key, even before the next report (#199 review), and whatever the
  review setting (#192 follow-up).
- One open request per item: asking again answers the existing one (200), nothing is recorded,
  audited or emailed twice; requests at once make one (the group lock, and 0077's index).
- Cloudoptics staff get an email with a link only (FQ3, S48): no workspace, application,
  resource name, option or amount. With the setting off the request is recorded only.
- Staff list, open and update requests (platform admin with MFA); every read and change is in
  the workspace's audit log, and the views and changes in the platform's too.
- Nothing is changed in AWS (AC8).

The captures ``apps/web/src/api/__fixtures__/deploy.buildrequest.json`` (the customer's) and
``deploy.buildrequests.staff.json`` (the staff list) are written here, and (3d-10c)
``deploy.options.withdrawn.json`` (the options answer with an option the drift check withdrew) and
``deploy.buildrequest.staff.closed.json`` (the staff answer for one closed request, and the 404
and 422 of that route; 0096: the request went open, contacted, closed, so when it was contacted
and closed and who closed it are all set; 3d-10d: the two 409s of a status change ``BUILD_MOVES``
refuses, contacted again and a closed request reopened).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from test_analytics import staff_email  # noqa: F401 - pytest fixture
from test_costmap_group_routes import WEB_FIXTURES
from test_costmap_routes import as_role
from test_deploy_review import audits
from test_deploy_routes_done import _write, stub_aws
from test_deploy_routes_read import (
    FARGATE,
    NOT_AVAILABLE,
    app_with_report,
    option_of,
    path,
    row_of,
    web_workload,
    write_report,
)
from test_identity import create_tenant
from test_profile_job import DAY1, clear, cw

from cloudoptics.costmap import build, deploy_jobs, deploy_routes
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.deploy.plan import Plan
from cloudoptics.costmap.deploy.rank import TRAFFIC_CHANGED
from cloudoptics.costmap.deploy_jobs import OptionEvalRow
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.costmap.report.copy import (
    BUILD_REJECTED,
    BUILD_REQUEST_RACE,
    BUILD_REQUEST_STATUS,
    BUILD_WITHDRAWN,
    REASON_TEXT,
)
from cloudoptics.costmap.review_routes import BUILD_REQUEST_NOT_FOUND
from cloudoptics.notifications.email import Email, set_mailer
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the CloudWatch fixture, used by name

STAFF = "/v1/admin/costmap/build-requests"
MOVE = "M14"
#: The email's link cut short: not a request id (fixed, so the capture is the same each run).
CUT_LINK_ID = "8f14e45f-ceea"


class Outbox:
    def __init__(self) -> None:
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        self.sent.append(email)


@pytest.fixture
def outbox() -> Iterator[Outbox]:
    box = Outbox()
    set_mailer(box)
    yield box
    set_mailer(None)


def advise_move(plan: Plan, move_id: str = MOVE) -> Plan:
    """``plan`` with the tune move listed (the fixture's moves couldn't be checked)."""
    return replace(
        plan,
        workloads=tuple(
            replace(
                wp,
                tune=tuple(
                    replace(m, status="listed", reason_key=None) if m.move_id == move_id else m
                    for m in wp.tune
                ),
            )
            for wp in plan.workloads
        ),
    )


def move_workload(plan: Plan, move_id: str = MOVE) -> str:
    return next(m.workload_id for wp in plan.workloads for m in wp.tune if m.move_id == move_id)


def requests(owner_sql, group: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT id, workload_id, item_id, kind, decision_key, status, changed_at, report_id, "
        "requested_by FROM map_build_request WHERE group_id = %s ORDER BY requested_at, id",
        group,
    )


async def ask(  # type: ignore[no-untyped-def]
    client: AsyncClient, headers, tenant: str, group: str, workload: str, item: str
):
    body = {"workloadId": workload, "itemId": item}
    return await client.post(path(tenant, group, "/build-requests"), headers=headers, json=body)


async def test_request_recorded_and_staff_emailed(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        member = await as_role(client, login, owner_sql, w.tenant, "member")
        wl = web_workload(plan)
        # Being checked by Cloudboosta: it may be asked for all the same (plan Task 28).
        r = await ask(client, member, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
        out = r.json()
        assert {k: out[k] for k in ("workloadId", "itemId", "status", "changed")} == {
            "workloadId": wl,
            "itemId": "ecs_fargate/x86_64",
            "status": "open",
            "changed": False,
        }
        [(rid, workload, item, kind, key, status, changed, report_id, by)] = requests(
            owner_sql, group
        )
        assert (str(rid), workload, item, kind, status, changed) == (
            out["id"],
            wl,
            "ecs_fargate/x86_64",
            "option",
            "open",
            None,
        )
        # Keyed on the item's decision key as the latest report stored it (0074).
        [(stored, latest)] = owner_sql(
            "SELECT e.decision_key, e.report_id FROM map_option_eval e JOIN map_report r "
            "ON r.id = e.report_id WHERE r.group_id = %s AND e.workload_id = %s "
            "AND e.option_id = 'ecs_fargate' AND e.variant = 'x86_64' "
            "ORDER BY r.created_at DESC LIMIT 1",
            group,
            wl,
        )
        assert key is not None and bytes(key) == bytes(stored) and report_id == latest
        me = (await client.get("/v1/me", headers=member)).json()["id"]
        assert str(by) == me
        [(actor, actor_id, target, before, after)] = audits(
            owner_sql, w.tenant, "costmap.build_requested"
        )
        assert (actor, str(actor_id), target, before) == ("user", me, out["id"], None)
        assert after == {
            "groupId": group,
            "workloadId": wl,
            "itemId": "ecs_fargate/x86_64",
            "kind": "option",
        }
        await costmap_jobs.settle()
        [email] = outbox.sent
        assert email.to == [staff_email]
        url = f"{get_settings().app_url.rstrip('/')}/staff/build-requests/{out['id']}"
        assert email.subject == "New build request"
        assert email.text == f"Request {out['id']}\n{url}"
        listed = await client.get(path(w.tenant, group, "/build-requests"), headers=w.headers)
        assert listed.status_code == 200
        assert listed.json() == [out]
        _write(
            "deploy.buildrequest.json",
            {
                "request": {"workloadId": wl, "itemId": "ecs_fargate/x86_64"},
                "status": 201,
                "response": out,
                "list": listed.json(),
            },
            {out["id"]: "00000000-0000-4000-8000-000000000b01"},
        )
    finally:
        clear(owner_sql, w)


async def test_email_leaks_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """S48: the email carries the request number and the staff link, nothing else."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        await write_report(
            w.tenant, group, advise_move(plan), contexts, at=DAY1 + timedelta(hours=2)
        )
        e = option_of(plan, FARGATE)
        for workload, item in (
            (web_workload(plan), "ecs_fargate/x86_64"),
            (move_workload(plan), MOVE),
        ):
            r = await ask(client, w.headers, w.tenant, group, workload, item)
            assert r.status_code == 201, r.text
        await costmap_jobs.settle()
        assert len(outbox.sent) == 2
        [(workspace,)] = owner_sql("SELECT name FROM tenant WHERE id = %s", w.tenant)
        [(application,)] = owner_sql("SELECT name FROM map_group WHERE id = %s", group)
        nodes = owner_sql("SELECT name, native_id FROM map_node WHERE tenant_id = %s", w.tenant)
        secrets = {
            workspace,
            application,
            load_catalogue().options["ecs_fargate"].title,
            load_moves().moves[MOVE].title,
            "ecs_fargate",
            MOVE,
            *(n for row in nodes for n in row if n),
            *(str(x) for x in (e.saving.p10, e.saving.p50, e.saving.p90) if e.saving),
            web_workload(plan),
            move_workload(plan),
        }
        secrets = {s for s in secrets if s and len(s) >= 3}
        app_url = get_settings().app_url.rstrip("/")
        for email in outbox.sent:
            assert email.subject == "New build request"
            first, second = email.text.split("\n")
            request_id = first.removeprefix("Request ")
            uuid.UUID(request_id)
            assert second == f"{app_url}/staff/build-requests/{request_id}"
            for part in (email.subject, email.text, email.html):
                rest = part.replace(request_id, "").replace(app_url, "")
                for s in secrets:
                    assert s not in rest, s
                assert "$" not in rest and not any(ch.isdigit() for ch in rest), rest
    finally:
        clear(owner_sql, w)


async def test_repeat_request_returns_existing(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        first = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert first.status_code == 201
        again = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert again.status_code == 200
        assert again.json() == first.json()
        assert len(requests(owner_sql, group)) == 1
        assert len(audits(owner_sql, w.tenant, "costmap.build_requested")) == 1
        await costmap_jobs.settle()
        assert len(outbox.sent) == 1
        # Once staff close it, asking again is a new request.
        staff = await login(staff_email, mfa=True)
        r = await client.patch(
            f"{STAFF}/{first.json()['id']}", headers=staff, json={"status": "closed"}
        )
        assert r.status_code == 200, r.text
        new = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert new.status_code == 201 and new.json()["id"] != first.json()["id"]
    finally:
        clear(owner_sql, w)


async def test_viewer_cannot_request(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
        r = await ask(client, viewer, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 403
        assert requests(owner_sql, group) == []
        r = await client.get(path(w.tenant, group, "/build-requests"), headers=viewer)
        assert (r.status_code, r.json()) == (200, [])
    finally:
        clear(owner_sql, w)


async def test_only_advised_items_of_the_latest_report(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """The item must be in the latest ready report, for that workload, and advised now."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        cases = (
            ("w-0123456789abcdef", "ecs_fargate/x86_64", 404),  # workload not in the report
            (wl, "apprunner", 404),  # not in the report
            (wl, "ecs_fargate", 404),  # the option has variants: its item id names one
            (wl, "ecs_fargate/arm64", 409),  # couldn't price: not advised
            (wl, MOVE, 409),  # couldn't check: not advised
        )
        for workload, item, code in cases:
            r = await ask(client, w.headers, w.tenant, group, workload, item)
            assert r.status_code == code, (item, r.text)
        assert requests(owner_sql, group) == []
        # Cloudboosta's rejection stands: the customer reads "Not recommended after
        # Cloudboosta's review", so it can't be asked for (#192 review).
        owner_sql(
            "UPDATE map_option_eval SET review = 'rejected' WHERE workload_id = %s "
            "AND option_id = 'ecs_fargate' AND variant = 'x86_64' AND report_id = (SELECT id "
            "FROM map_report WHERE group_id = %s AND status = 'ready' "
            "ORDER BY created_at DESC LIMIT 1)",
            wl,
            group,
        )
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        assert requests(owner_sql, group) == []
        # Unknown fields and malformed ids are refused.
        body = {"workloadId": wl, "itemId": "ecs_fargate/x86_64", "x": 1}
        r = await client.post(
            path(w.tenant, group, "/build-requests"), headers=w.headers, json=body
        )
        assert r.status_code == 422
        r = await ask(client, w.headers, w.tenant, group, "web", "ecs_fargate/x86_64")
        assert r.status_code == 422
    finally:
        clear(owner_sql, w)


async def test_an_option_the_drift_check_withdrew_is_not_advised(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """The daily drift check withdrew the option (plan Task 37): it stays in the plan as listed
    with ``TRAFFIC_CHANGED``, and the report job marks a request on it changed (``deploy_reviews``
    step 2), so it can't be asked for now (#199 verify: with its own code and wording)."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        withdrawn = with_fargate(
            plan,
            lambda o: replace(o, status="listed", reason_key=TRAFFIC_CHANGED, review_needed=False),
        )
        await write_report(w.tenant, group, withdrawn, contexts, at=DAY1 + timedelta(hours=2))
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        # Its own reason, in the words the customer reads on the row (not "not advised").
        assert (r.json()["code"], r.json()["title"]) == ("build_withdrawn", BUILD_WITHDRAWN)
        assert requests(owner_sql, group) == []
    finally:
        clear(owner_sql, w)


WITHDRAWN_CAPTURE = "deploy.options.withdrawn.json"


def committed_withdrawn_reason() -> str | None:
    """The withdrawn row's reason in the committed capture (None before the first run)."""
    capture = WEB_FIXTURES / WITHDRAWN_CAPTURE
    if not capture.exists():
        return None
    body = json.loads(capture.read_text(encoding="utf-8"))
    rows = [o for wl in body["workloads"] for o in wl["options"]]
    [reason] = [o["reason"] for o in rows if o["itemId"] == "ecs_fargate/x86_64"]
    return str(reason)


async def test_options_capture_with_a_withdrawn_option(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw, outbox: Outbox
) -> None:
    """3d-10c: the options answer with an option the daily drift check withdrew, captured for the
    web. The row is listed with ``TRAFFIC_CHANGED``'s sentence, the only thing that tells it apart
    from a listed option that may be asked for; the web hides "Ask Cloudboosta to build this" on it
    by that sentence (screenWords ``askable``), checked against this capture
    (deployCaptures.test.ts). So the committed capture must hold the API's words: if they change,
    this run rewrites the capture and fails until the rewritten file is committed."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        withdrawn = with_fargate(
            plan,
            lambda o: replace(o, status="listed", reason_key=TRAFFIC_CHANGED, review_needed=False),
        )
        await write_report(w.tenant, group, withdrawn, contexts, at=DAY1 + timedelta(hours=2))
        r = await client.get(path(w.tenant, group, "/options"), headers=w.headers)
        assert r.status_code == 200, r.text
        body = r.json()
        row = row_of(body, wl, FARGATE)
        assert (row["status"], row["reason"]) == ("listed", REASON_TEXT[TRAFFIC_CHANGED])
        # Another listed row of the same answer, with another reason, may be asked for.
        lam = row_of(body, wl, ("lambda_event", "x86_64"))
        assert lam["status"] == "listed" and lam["reason"] != row["reason"]
        assert (await ask(client, w.headers, w.tenant, group, wl, lam["itemId"])).status_code == 201
        # The row the capture shows withdrawn is the one the API refuses as withdrawn.
        r = await ask(client, w.headers, w.tenant, group, wl, row["itemId"])
        assert (r.status_code, r.json()["code"]) == (409, "build_withdrawn")
        before = committed_withdrawn_reason()
        _write(WITHDRAWN_CAPTURE, body, {})
        assert before in (None, row["reason"]), (
            f"The API's withdrawn reason changed: commit the rewritten {WITHDRAWN_CAPTURE}, and "
            "update WITHDRAWN_REASON in apps/web/src/pages/applications/screenWords.ts to match"
        )
    finally:
        clear(owner_sql, w)


async def test_build_request_survives_withdrawal_and_is_flagged(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        moved = advise_move(plan)
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=2))
        wl, mwl = web_workload(plan), move_workload(plan)
        option = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()
        move = (await ask(client, w.headers, w.tenant, group, mwl, MOVE)).json()
        # The move's key is the one the report stored (0077).
        [(key,)] = owner_sql("SELECT decision_key FROM map_build_request WHERE id = %s", move["id"])
        [(stored,)] = owner_sql(
            "SELECT e.decision_key FROM map_move_eval e JOIN map_report r ON r.id = e.report_id "
            "WHERE r.group_id = %s AND e.workload_id = %s AND e.move_id = %s "
            "ORDER BY r.created_at DESC LIMIT 1",
            group,
            mwl,
            MOVE,
        )
        assert key is not None and bytes(key) == bytes(stored)
        # A new report withdraws the option and keeps the move as it was.
        withdrawn = replace(
            moved,
            workloads=tuple(
                replace(
                    wp,
                    options=tuple(o for o in wp.options if (o.option_id, o.variant) != FARGATE),
                )
                for wp in moved.workloads
            ),
        )
        await write_report(w.tenant, group, withdrawn, contexts, at=DAY1 + timedelta(hours=3))
        mine = (
            await client.get(path(w.tenant, group, "/build-requests"), headers=w.headers)
        ).json()
        assert {r["id"]: r["changed"] for r in mine} == {option["id"]: True, move["id"]: False}
        assert {r["id"]: r["status"] for r in mine} == {option["id"]: "open", move["id"]: "open"}
        staff = await login(staff_email, mfa=True)
        listed = (await client.get(STAFF, headers=staff)).json()
        flags = {r["id"]: r["changed"] for r in listed if r["id"] in {option["id"], move["id"]}}
        assert flags == {option["id"]: True, move["id"]: False}
    finally:
        clear(owner_sql, w)


async def test_request_changes_nothing_in_aws(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        # From here on (the setup profiles CloudWatch): every boto3 client and AWS call.
        aws_calls = stub_aws(monkeypatch)
        r = await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 201
        await costmap_jobs.settle()
        assert aws_calls == [], f"AWS was touched: {aws_calls}"
    finally:
        clear(owner_sql, w)


async def test_email_off_records_only(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        monkeypatch.setattr(get_settings(), "costmap_build_request_email", False)
        r = await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 201
        await costmap_jobs.settle()
        assert outbox.sent == []
        assert len(requests(owner_sql, group)) == 1
        assert len(audits(owner_sql, w.tenant, "costmap.build_requested")) == 1
    finally:
        clear(owner_sql, w)


async def test_no_email_when_the_request_is_not_recorded(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The email goes once the request is committed: a request that fails after it was
    recorded and audited (here, building the answer) rolls back and sends nothing."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        real = deploy_routes._build_request

        def fail(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("answer failed")

        monkeypatch.setattr(deploy_routes, "_build_request", fail)
        r = await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 500 and r.json()["code"] == "internal_error"
        [logged] = [rec.getMessage() for rec in caplog.records if rec.name == "cloudoptics.main"]
        assert logged.startswith("unhandled error RuntimeError (no cause) at ")
        monkeypatch.setattr(deploy_routes, "_build_request", real)
        await costmap_jobs.settle()
        assert outbox.sent == []
        assert requests(owner_sql, group) == []
    finally:
        clear(owner_sql, w)


REVIEWS = "/v1/admin/costmap/reviews"


async def reject_fargate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, group: str, email: str
) -> None:
    """Cloudboosta's technical lead rejects the pending review (no report runs after it)."""
    [(review,)] = owner_sql(
        "SELECT id FROM map_review WHERE group_id = %s AND status = 'pending'", group
    )
    staff = await login(email, mfa=True)
    body = {"decision": "rejected", "note": "Not for this application."}
    r = await client.post(f"{REVIEWS}/{review}", headers=staff, json=body)
    assert r.status_code == 200, r.text


async def test_rejection_counts_before_the_next_report(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 review 1: staff reject the option; the report isn't made again, but it can no
    longer be asked for. A rejection under another key (the option's facts changed since)
    doesn't count."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        await reject_fargate(client, login, owner_sql, group, staff_email)
        [(review,)] = owner_sql(
            "SELECT review FROM map_option_eval e JOIN map_report r ON r.id = e.report_id "
            "WHERE r.group_id = %s AND e.option_id = 'ecs_fargate' AND e.variant = 'x86_64' "
            "ORDER BY r.created_at DESC LIMIT 1",
            group,
        )
        assert review == "pending"  # the report row still says so: the decision is what counts
        r = await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        assert r.json()["title"] == BUILD_REJECTED
        await costmap_jobs.settle()
        assert requests(owner_sql, group) == [] and outbox.sent == []
        owner_sql(
            "UPDATE map_review SET decision_key = %s WHERE group_id = %s AND status = 'rejected'",
            b"\x01" * 32,
            group,
        )
        r = await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
    finally:
        clear(owner_sql, w)


async def test_open_request_marked_changed_when_its_option_is_rejected(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 review 1: asked for while being checked, then rejected: the next report marks the
    request changed (the advice it asked about is no longer advice)."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        made = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()
        await reject_fargate(client, login, owner_sql, group, staff_email)
        # Asking again now is refused, not answered with the open request.
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        mine = (
            await client.get(path(w.tenant, group, "/build-requests"), headers=w.headers)
        ).json()
        assert [(m["id"], m["changed"]) for m in mine] == [(made["id"], False)]
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        mine = (
            await client.get(path(w.tenant, group, "/build-requests"), headers=w.headers)
        ).json()
        assert [(m["id"], m["changed"], m["status"]) for m in mine] == [(made["id"], True, "open")]
    finally:
        clear(owner_sql, w)


def with_fargate(plan: Plan, change: Callable[[Any], Any]) -> Plan:
    """The plan with ``change`` applied to Fargate's option row and nothing else."""
    return replace(
        plan,
        workloads=tuple(
            replace(
                wp,
                options=tuple(
                    change(o) if (o.option_id, o.variant) == FARGATE else o for o in wp.options
                ),
            )
            for wp in plan.workloads
        ),
    )


def saving_moved(plan: Plan, by: Decimal | int = 1000) -> Plan:
    """The plan with Fargate's saving moved by ``by`` dollars a month and nothing else: the same
    decision key, past the re-check threshold (X5), so the report job opens a new review."""

    def shifted(e: Any) -> Any:
        s = e.saving
        return replace(e, saving=replace(s, p10=s.p10 + by, p50=s.p50 + by, p90=s.p90 + by))

    return with_fargate(plan, shifted)


def fargate_reviews(owner_sql, group: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    """Fargate's reviews, oldest first: status and key."""
    return owner_sql(
        "SELECT status, decision_key FROM map_review WHERE group_id = %s "
        "AND option_id = 'ecs_fargate' AND variant = 'x86_64' ORDER BY created_at, id",
        group,
    )


def fargate_row_review(owner_sql, group: str) -> Any:  # type: ignore[no-untyped-def]
    """The latest report's Fargate row ``review``."""
    [(review,)] = owner_sql(
        "SELECT review FROM map_option_eval e JOIN map_report r ON r.id = e.report_id "
        "WHERE r.group_id = %s AND e.option_id = 'ecs_fargate' AND e.variant = 'x86_64' "
        "ORDER BY r.created_at DESC LIMIT 1",
        group,
    )
    return review


def close_all(owner_sql, group: str) -> None:  # type: ignore[no-untyped-def]
    owner_sql("UPDATE map_build_request SET status = 'closed' WHERE group_id = %s", group)


async def test_a_rechecked_option_can_be_asked_for_again(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 re-review: rejected, then the saving moves past the re-check threshold under the
    same key and the report job opens a new review. The newest review under the key counts:
    being checked again it can be asked for (the plan's rule), and approved it can too, at once
    and after the next report."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        await reject_fargate(client, login, owner_sql, group, staff_email)
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        moved = saving_moved(plan)
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=2))
        [(old, key), (new, same)] = fargate_reviews(owner_sql, group)
        assert (old, new, same) == ("rejected", "pending", key)
        assert fargate_row_review(owner_sql, group) == "pending"
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
        close_all(owner_sql, group)
        [(review,)] = owner_sql(
            "SELECT id FROM map_review WHERE group_id = %s AND status = 'pending'", group
        )
        staff = await login(staff_email, mfa=True)
        r = await client.post(f"{REVIEWS}/{review}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 200, r.text
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
        close_all(owner_sql, group)
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=3))
        assert fargate_row_review(owner_sql, group) == "approved"
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
    finally:
        clear(owner_sql, w)


async def test_rejected_again_after_the_recheck(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 re-review: re-checked after a rejection and rejected again: refused at once, and
    after the next report."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        await reject_fargate(client, login, owner_sql, group, staff_email)
        moved = saving_moved(plan)
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=2))
        await reject_fargate(client, login, owner_sql, group, staff_email)
        assert [s for s, _ in fargate_reviews(owner_sql, group)] == ["rejected", "rejected"]
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        assert r.json()["title"] == BUILD_REJECTED
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=3))
        assert fargate_row_review(owner_sql, group) == "rejected"
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        await costmap_jobs.settle()
        assert requests(owner_sql, group) == [] and outbox.sent == []
    finally:
        clear(owner_sql, w)


async def test_a_rejection_counts_with_review_off(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#192 follow-up (replaces #199 verify's rule): staff reject the option, then review is
    switched off (FQ1: once judges (a) and (a2) pass). The rejection stands under the option's
    key whatever the setting: the next report's row says ``rejected``, so the request is refused
    (409, ``BUILD_REJECTED``). With review off nobody re-checks, so a saving $1,000 higher under
    the same key doesn't release it (coordinator's decision, ADR-024): still rejected, hidden
    and refused. A report stored before this change (review off then ignored rejections) has no
    review on the row: the customer reads the option recommended, and though its newest review
    under the key is the rejection, the request follows the row (#199 verify: a staff decision
    is read only while the row is pending). Only a new key (an answer changed) releases it."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        item = "ecs_fargate/x86_64"
        detail = path(w.tenant, group, f"/options/{wl}/ecs_fargate?variant=x86_64")
        await reject_fargate(client, login, owner_sql, group, staff_email)
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        off = with_fargate(plan, lambda o: replace(o, review_needed=False))
        await write_report(
            w.tenant, group, off, contexts, at=DAY1 + timedelta(hours=2), review_on=False
        )
        assert fargate_row_review(owner_sql, group) == "rejected"
        assert [s for s, _ in fargate_reviews(owner_sql, group)] == ["rejected"]
        r = await ask(client, w.headers, w.tenant, group, wl, item)
        assert r.status_code == 409, r.text
        assert r.json()["title"] == BUILD_REJECTED
        # The saving $1,000 higher under the same key: still rejected and hidden.
        await write_report(
            w.tenant,
            group,
            saving_moved(off),
            contexts,
            at=DAY1 + timedelta(hours=2, minutes=30),
            review_on=False,
        )
        assert fargate_row_review(owner_sql, group) == "rejected"
        assert [s for s, _ in fargate_reviews(owner_sql, group)] == ["rejected"]
        r = await client.get(path(w.tenant, group, "/options"), headers=w.headers)
        [row] = [
            o
            for wk in r.json()["workloads"]
            for o in wk["options"]
            if (o["optionId"], o["variant"]) == FARGATE
        ]
        assert (row["review"], row["saving"], row["payback"]) == ("rejected", None, None), row
        assert (await client.get(detail, headers=w.headers)).status_code == 404
        r = await ask(client, w.headers, w.tenant, group, wl, item)
        assert r.status_code == 409, r.text
        assert r.json()["title"] == BUILD_REJECTED
        await costmap_jobs.settle()
        assert requests(owner_sql, group) == [] and outbox.sent == []
        # A report stored before this change: no review on its row. The request follows it.
        owner_sql(
            "UPDATE map_option_eval SET review = NULL WHERE option_id = 'ecs_fargate' "
            "AND variant = 'x86_64' AND report_id = (SELECT id FROM map_report "
            "WHERE group_id = %s AND status = 'ready' ORDER BY created_at DESC LIMIT 1)",
            group,
        )
        r = await ask(client, w.headers, w.tenant, group, wl, item)
        assert r.status_code == 201, r.text
        close_all(owner_sql, group)
        # A new key releases it.
        changed = [replace(c, answers=replace(c.answers, busiest="weekend")) for c in contexts]
        await write_report(
            w.tenant, group, off, changed, at=DAY1 + timedelta(hours=3), review_on=False
        )
        assert fargate_row_review(owner_sql, group) is None
        assert [s for s, _ in fargate_reviews(owner_sql, group)] == ["rejected"]
        r = await client.get(path(w.tenant, group, "/options"), headers=w.headers)
        assert r.status_code == 200, r.text
        [shown] = [
            o
            for wk in r.json()["workloads"]
            for o in wk["options"]
            if (o["optionId"], o["variant"]) == FARGATE
        ]
        assert shown["status"] == "recommended" and shown["saving"] is not None
        assert (await client.get(detail, headers=w.headers)).status_code == 200
        r = await ask(client, w.headers, w.tenant, group, wl, item)
        assert r.status_code == 201, r.text
    finally:
        clear(owner_sql, w)


async def test_a_later_approval_under_the_key_beats_the_rejection_with_review_off(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#192 follow-up, #204 review: with review off the newest decided review under the key
    decides. Rejected at a saving; the saving moves past the re-gate threshold and a re-check
    opens (review on). With review off the open re-check, undecided, releases nothing: still
    rejected. Review back on, staff approve the re-check; with review off again the approval
    counts whatever the saving does under the key (here past the approval's own threshold):
    shown, and it can be asked for."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        saving = option_of(plan, FARGATE).saving
        assert saving is not None and saving.p10 > 0
        gap = max(saving.p50 / 4, Decimal(50))  # X5's threshold for the rejected saving
        await reject_fargate(client, login, owner_sql, group, staff_email)
        moved = saving_moved(plan, gap * Decimal("1.2"))
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=2))
        [(old, key), (new, same)] = fargate_reviews(owner_sql, group)
        assert (old, new, same) == ("rejected", "pending", key)

        def off(p: Plan) -> Plan:
            return with_fargate(p, lambda o: replace(o, review_needed=False))

        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        await write_report(
            w.tenant, group, off(moved), contexts, at=DAY1 + timedelta(hours=3), review_on=False
        )
        assert fargate_row_review(owner_sql, group) == "rejected"
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 409, r.text
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", True)
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=4))
        assert fargate_row_review(owner_sql, group) == "pending"
        [(review,)] = owner_sql(
            "SELECT id FROM map_review WHERE group_id = %s AND status = 'pending'", group
        )
        staff = await login(staff_email, mfa=True)
        r = await client.post(f"{REVIEWS}/{review}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 200, r.text
        close_all(owner_sql, group)
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        approved_p50 = saving.p50 + gap * Decimal("1.2")
        far = saving_moved(plan, gap * Decimal("1.2") + approved_p50 + 100)
        await write_report(
            w.tenant, group, off(far), contexts, at=DAY1 + timedelta(hours=5), review_on=False
        )
        assert [s for s, _ in fargate_reviews(owner_sql, group)] == ["rejected", "approved"]
        assert fargate_row_review(owner_sql, group) is None
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
    finally:
        clear(owner_sql, w)


def without_fargate(plan: Plan) -> Plan:
    """The plan with Fargate gone from every workload's options: the item left the plan."""
    return replace(
        plan,
        workloads=tuple(
            replace(wp, options=tuple(o for o in wp.options if (o.option_id, o.variant) != FARGATE))
            for wp in plan.workloads
        ),
    )


@pytest.mark.parametrize("gone", ["superseded", "withdrawn"])
async def test_a_newer_approval_beats_an_older_rejection_once_no_longer_live(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
    gone: str,
) -> None:
    """#204 review (the reviewer's probe): with review off the newest decided review under the
    key decides, so an older rejection never beats a newer approval, even one no longer live.
    Rejected under the key; the saving moves, a re-check opens and staff approve it. Then, review
    still on, either the saving moves again past the approval's threshold (the approval is
    superseded and a new re-check opens, undecided) or the item leaves the plan (the approval is
    withdrawn) and comes back under the key. With review off the approval decides: shown, and
    it can be asked for."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        saving = option_of(plan, FARGATE).saving
        assert saving is not None and saving.p10 > 0
        gap = max(saving.p50 / 4, Decimal(50))  # X5's threshold for the rejected saving
        await reject_fargate(client, login, owner_sql, group, staff_email)
        moved = saving_moved(plan, gap * Decimal("1.2"))
        await write_report(w.tenant, group, moved, contexts, at=DAY1 + timedelta(hours=2))
        [(review,)] = owner_sql(
            "SELECT id FROM map_review WHERE group_id = %s AND status = 'pending'", group
        )
        staff = await login(staff_email, mfa=True)
        r = await client.post(f"{REVIEWS}/{review}", headers=staff, json={"decision": "approved"})
        assert r.status_code == 200, r.text
        if gone == "superseded":
            approved_p50 = saving.p50 + gap * Decimal("1.2")
            last = saving_moved(plan, gap * Decimal("1.2") + approved_p50 + 100)
            await write_report(w.tenant, group, last, contexts, at=DAY1 + timedelta(hours=3))
            statuses = ["rejected", "superseded", "pending"]
        else:
            last = moved
            await write_report(
                w.tenant, group, without_fargate(moved), contexts, at=DAY1 + timedelta(hours=3)
            )
            statuses = ["rejected", "superseded"]
        assert [s for s, _ in fargate_reviews(owner_sql, group)] == statuses
        monkeypatch.setattr(get_settings(), "costmap_deploy_review", False)
        off = with_fargate(last, lambda o: replace(o, review_needed=False))
        await write_report(
            w.tenant, group, off, contexts, at=DAY1 + timedelta(hours=4), review_on=False
        )
        assert fargate_row_review(owner_sql, group) is None
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
    finally:
        clear(owner_sql, w)


async def test_present_setup_is_not_requestable(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
) -> None:
    """#199 review 2: the report job stores the workload's present setup as a ``listed`` option
    row (``present_row``, first in ``plan_rows``); it isn't advice, so it can't be asked for."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        assert all(e.option_id != "ec2_instance" for wp in plan.workloads for e in wp.options)
        present = OptionEvalRow(wl, "ec2_instance", "x86_64", "listed", list_month_usd=Decimal(100))
        real = deploy_jobs.plan_rows
        monkeypatch.setattr(deploy_jobs, "plan_rows", lambda p, _: real(p, (present,)))
        await write_report(w.tenant, group, plan, contexts, at=DAY1 + timedelta(hours=2))
        [(status,)] = owner_sql(
            "SELECT e.status FROM map_option_eval e JOIN map_report r ON r.id = e.report_id "
            "WHERE r.group_id = %s AND e.workload_id = %s AND e.option_id = 'ec2_instance' "
            "ORDER BY r.created_at DESC LIMIT 1",
            group,
            wl,
        )
        assert status == "listed"
        r = await ask(client, w.headers, w.tenant, group, wl, "ec2_instance/x86_64")
        assert r.status_code == 404, r.text
        await costmap_jobs.settle()
        assert requests(owner_sql, group) == [] and outbox.sent == []
        # The plan's own items still can be.
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
    finally:
        clear(owner_sql, w)


async def test_requests_at_once_make_one_request(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 review 4: four requests for one item at once make one request and one email, under
    the group lock and, without it, under 0077's index."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)

        async def four() -> list[Any]:
            return list(
                await asyncio.gather(
                    *(
                        ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
                        for _ in range(4)
                    )
                )
            )

        got = await four()
        assert sorted(r.status_code for r in got) == [200, 200, 200, 201]
        assert len({r.json()["id"] for r in got}) == 1
        # Closed: the next requests make one new request, with no lock at all.
        owner_sql("UPDATE map_build_request SET status = 'closed' WHERE group_id = %s", group)

        async def no_lock(*args: Any, **kwargs: Any) -> None:
            return None

        monkeypatch.setattr(build, "lock_connection", no_lock)
        got = await four()
        assert sorted(r.status_code for r in got) == [200, 200, 200, 201], [r.text for r in got]
        assert len({r.json()["id"] for r in got}) == 1
        assert sorted(r[5] for r in requests(owner_sql, group)) == ["closed", "open"]
        assert len(audits(owner_sql, w.tenant, "costmap.build_requested")) == 2
        await costmap_jobs.settle()
        assert len(outbox.sent) == 2
    finally:
        clear(owner_sql, w)


async def test_open_request_gone_meanwhile_answers_409_not_500(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 review 4: a repeat meets 0077's index and answers the open request; if that request
    can't be read (staff closed it in between: their PATCH takes no group lock), it's 409, never
    500, and nothing is recorded, audited or emailed."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        first = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert first.status_code == 201
        calls: list[Any] = []

        async def gone(session: Any, keys: Any) -> Any:
            calls.append(keys)
            return None

        monkeypatch.setattr(deploy_routes, "_open_request", gone)
        again = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert again.status_code == 409, again.text
        assert again.json()["title"] == BUILD_REQUEST_RACE and len(calls) == 1
        assert len(requests(owner_sql, group)) == 1
        assert len(audits(owner_sql, w.tenant, "costmap.build_requested")) == 1
        await costmap_jobs.settle()
        assert len(outbox.sent) == 1
    finally:
        clear(owner_sql, w)


# --- Staff --------------------------------------------------------------------------------------


async def test_staff_build_request_routes_need_admin_and_mfa(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        rid = (
            await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        ).json()["id"]
        member = await as_role(client, login, owner_sql, w.tenant, "member")
        no_mfa = await login(staff_email)
        for method, url, body in (
            ("GET", STAFF, None),
            ("GET", f"{STAFF}/{rid}", None),
            ("PATCH", f"{STAFF}/{rid}", {"status": "contacted"}),
        ):
            for headers in (w.headers, member):
                r = await client.request(method, url, headers=headers, json=body)
                assert r.status_code == 403, (method, url)
            r = await client.request(method, url, headers=no_mfa, json=body)
            assert r.status_code == 401 and r.json()["code"] == "mfa_required"
        [(_, _, _, _, _, status, *_)] = requests(owner_sql, group)
        assert status == "open"
    finally:
        clear(owner_sql, w)


async def test_staff_list_view_and_update_are_audited(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        rid = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()["id"]
        staff = await login(staff_email, mfa=True)
        r = await client.get(STAFF, headers=staff)
        assert r.status_code == 200, r.text
        [row] = [x for x in r.json() if x["id"] == rid]
        _write(
            "deploy.buildrequests.staff.json",
            [{**row, "workspaceName": "Example workspace", "requestedByEmail": "ada@example.com"}],
            {rid: "00000000-0000-4000-8000-000000000b01"},
        )
        [(workspace,)] = owner_sql("SELECT name FROM tenant WHERE id = %s", w.tenant)
        [(owner_email,)] = owner_sql(
            "SELECT u.email FROM app_user u JOIN map_build_request b ON b.requested_by = u.id "
            "WHERE b.id = %s",
            rid,
        )
        assert row["workspaceName"] == workspace
        assert (row["workloadId"], row["itemId"], row["kind"], row["status"]) == (
            wl,
            "ecs_fargate/x86_64",
            "option",
            "open",
        )
        assert row["itemTitle"] == load_catalogue().options["ecs_fargate"].title
        assert row["requestedByEmail"] == owner_email
        assert row["changed"] is False and row["applicationName"]
        [(actor, _, _, _, after)] = audits(owner_sql, w.tenant, "costmap.build_requests_listed")
        assert actor == "staff" and rid in after["requestIds"]
        # One request: audited in the workspace's chain and the platform's.
        r = await client.get(f"{STAFF}/{rid}", headers=staff)
        assert r.status_code == 200 and r.json() == row
        assert len(audits(owner_sql, w.tenant, "costmap.build_request_viewed")) == 1
        assert len(audits(owner_sql, w.tenant, "costmap.build_request_viewed", platform=True)) == 1
        # Contacted, then closed; each change audited with before and after.
        r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "contacted"})
        assert r.status_code == 200 and r.json()["status"] == "contacted"
        again = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "contacted"})
        assert (again.status_code, again.json()["title"]) == (
            409,
            BUILD_REQUEST_STATUS.format(status="contacted"),
        )
        r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "closed"})
        assert r.status_code == 200 and r.json()["status"] == "closed"
        reopen = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "contacted"})
        assert (reopen.status_code, reopen.json()["title"]) == (
            409,
            BUILD_REQUEST_STATUS.format(status="closed"),
        )
        r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "open"})
        assert r.status_code == 422
        changes = audits(owner_sql, w.tenant, "costmap.build_request_updated")
        assert [(a[0], a[2], a[3]["status"], a[4]["status"]) for a in changes] == [
            ("staff", rid, "open", "contacted"),
            ("staff", rid, "contacted", "closed"),
        ]
        assert len(audits(owner_sql, w.tenant, "costmap.build_request_updated", platform=True)) == 2
        # Closed requests leave the working list; they can be asked for by status.
        r = await client.get(STAFF, headers=staff)
        assert rid not in {x["id"] for x in r.json()}
        r = await client.get(STAFF, headers=staff, params={"status": "closed"})
        assert rid in {x["id"] for x in r.json()}
        # The email's link still opens it by id, closed (3d-10c: the staff page reads it so when
        # it is not in the working list); a request that is gone is a 404, a cut id a 422.
        # It went open, contacted, closed: when it was contacted and closed, and who closed it
        # (0096), all three set in the capture.
        closed = await client.get(f"{STAFF}/{rid}", headers=staff)
        stamped = closed.json()
        assert stamped["contactedAt"] is not None and stamped["closedAt"] is not None
        # The times as sent, before ``stable`` fixes them for the capture: seconds with six
        # fraction digits (microseconds), or none when the microsecond is 0 (3d-10d: the web reads
        # them through ``lib/time.ts``, whose tests use this shape).
        for at in (stamped["contactedAt"], stamped["closedAt"]):
            assert SENT_STAMP.fullmatch(at), at
        assert closed.status_code == 200 and stamped == {
            **row,
            "status": "closed",
            "contactedAt": stamped["contactedAt"],
            "closedAt": stamped["closedAt"],
            "closedByEmail": staff_email,
        }
        gone = await client.get(f"{STAFF}/{uuid.uuid4()}", headers=staff)
        assert (gone.status_code, gone.json()["title"]) == (404, BUILD_REQUEST_NOT_FOUND)
        cut = await client.get(f"{STAFF}/{CUT_LINK_ID}", headers=staff)
        assert cut.status_code == 422
        _write(
            "deploy.buildrequest.staff.closed.json",
            {
                "closed": {
                    **stamped,
                    "workspaceName": "Example workspace",
                    "requestedByEmail": "ada@example.com",
                    "closedByEmail": "grace@example.com",
                },
                "notFound": {"status": gone.status_code, "body": gone.json()},
                "badId": {"status": cut.status_code, "body": cut.json()},
                "alreadyContacted": {"status": again.status_code, "body": again.json()},
                "alreadyClosed": {"status": reopen.status_code, "body": reopen.json()},
            },
            {rid: "00000000-0000-4000-8000-000000000b01"},
        )
        # The customer sees the status.
        mine = (
            await client.get(path(w.tenant, group, "/build-requests"), headers=w.headers)
        ).json()
        assert [m["status"] for m in mine] == ["closed"]
    finally:
        clear(owner_sql, w)


#: A time as the API sends it: seconds, then six fraction digits (microseconds) unless the
#: microsecond is 0.
SENT_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?(Z|[+-]\d\d:\d\d)")
#: The staff row's fields that say when a request was contacted and closed and who closed it
#: (0096): staff only.
STAFF_TIMES = ("contactedAt", "closedAt", "closedByEmail")
#: The customer's ``BuildRequestOut``, exactly (no staff time or email).
CUSTOMER_KEYS = {"id", "workloadId", "itemId", "status", "requestedAt", "changed"}


def times(owner_sql, rid: str) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT contacted_at, closed_at, closed_by_email FROM map_build_request WHERE id = %s", rid
    )
    return tuple(row)


def db_now(owner_sql) -> datetime:  # type: ignore[no-untyped-def]
    [(now,)] = owner_sql("SELECT now()")
    return now  # type: ignore[no-any-return]


def answered_times(body: dict[str, Any]) -> tuple[Any, ...]:
    """The answer's three staff fields, the times parsed."""
    at = (body["contactedAt"], body["closedAt"])
    return (*(None if a is None else datetime.fromisoformat(a) for a in at), body["closedByEmail"])


async def test_staff_record_when_contacted_and_closed_and_by_whom(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """0096: marking a request contacted records when, in the same change as the status;
    closing it records when and the closing staff member's sign-in email (as a review decision
    records ``decided_by_email``). The staff list, the request by id and the change's answer all
    carry them, and a closed request keeps them (it can't move again)."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        rid = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()["id"]
        staff = await login(staff_email, mfa=True)
        r = await client.get(f"{STAFF}/{rid}", headers=staff)
        assert r.status_code == 200 and answered_times(r.json()) == (None, None, None)
        assert times(owner_sql, rid) == (None, None, None)
        before = db_now(owner_sql)
        r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "contacted"})
        after = db_now(owner_sql)
        assert r.status_code == 200, r.text
        contacted_at, closed_at, closed_by = times(owner_sql, rid)
        assert before <= contacted_at <= after and (closed_at, closed_by) == (None, None)
        assert answered_times(r.json()) == (contacted_at, None, None)
        before = db_now(owner_sql)
        r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "closed"})
        after = db_now(owner_sql)
        assert r.status_code == 200, r.text
        stored = times(owner_sql, rid)
        assert stored[0] == contacted_at, "closing must keep when it was contacted"
        assert before <= stored[1] <= after and stored[2] == staff_email
        closed = r.json()
        assert answered_times(closed) == stored
        # The same in the request by id and in the staff list of closed requests.
        by_id = await client.get(f"{STAFF}/{rid}", headers=staff)
        assert by_id.status_code == 200 and by_id.json() == closed
        listed = await client.get(STAFF, headers=staff, params={"status": "closed"})
        assert [x for x in listed.json() if x["id"] == rid] == [closed]
        # A closed request stays closed, so its times are never overwritten.
        for again in ("contacted", "closed"):
            r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": again})
            assert r.status_code == 409
        assert times(owner_sql, rid) == stored
    finally:
        clear(owner_sql, w)


async def test_closing_an_open_request_records_no_contact(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """0096: open straight to closed records when and who closed it; ``contacted_at`` stays
    empty, since staff never marked it contacted."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        rid = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()["id"]
        staff = await login(staff_email, mfa=True)
        before = db_now(owner_sql)
        r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "closed"})
        after = db_now(owner_sql)
        assert r.status_code == 200, r.text
        contacted_at, closed_at, closed_by = times(owner_sql, rid)
        assert contacted_at is None and before <= closed_at <= after and closed_by == staff_email
        assert answered_times(r.json()) == (None, closed_at, staff_email)
        by_id = (await client.get(f"{STAFF}/{rid}", headers=staff)).json()
        assert answered_times(by_id) == (None, closed_at, staff_email)
    finally:
        clear(owner_sql, w)


async def test_customer_answers_carry_no_staff_times_or_email(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """0096: the customer's build request answers keep their shape (``BuildRequestOut``) through
    contacted and closed: no contact or close time, and never the staff member's email."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        mine = path(w.tenant, group, "/build-requests")
        first = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        rid = first.json()["id"]
        answers = [first]
        staff = await login(staff_email, mfa=True)
        for status_ in ("contacted", "closed"):
            r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": status_})
            assert r.status_code == 200 and r.json()["closedByEmail"] in (None, staff_email)
            answers.append(await client.get(mine, headers=w.headers))
        assert times(owner_sql, rid)[2] == staff_email
        # Asked again once closed: a new request, the closed one still listed.
        answers.append(await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64"))
        answers.append(await client.get(mine, headers=w.headers))
        rows: list[dict[str, Any]] = []
        for a in answers:
            assert a.status_code in (200, 201), a.text
            assert staff_email not in a.text
            body = a.json()
            rows.extend(body if isinstance(body, list) else [body])
        assert {r["status"] for r in rows} == {"open", "contacted", "closed"}
        for row in rows:
            assert set(row) == CUSTOMER_KEYS, sorted(set(row) - CUSTOMER_KEYS)
    finally:
        clear(owner_sql, w)


async def test_status_changes_audited_workspace_first_and_shown_in_the_customers_log(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """0096: each status change is written to the workspace's chain, then to the platform chain,
    as before. The workspace's audit log (``GET /v1/tenants/{t}/audit-log``) shows the customer
    each change with its time and the staff member who made it, name and email, as for every
    staff action since 0041 (support-access transparency). The row's payload is the status and
    the item only: none of 0096's columns, and no staff note."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        rid = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()["id"]
        staff = await login(staff_email, mfa=True)
        for status_ in ("contacted", "closed"):
            r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": status_})
            assert r.status_code == 200, r.text
        assert times(owner_sql, rid)[2] == staff_email
        rows = owner_sql(
            "SELECT tenant_id, actor_type, before, after, user_agent FROM audit_log "
            "WHERE action = 'costmap.build_request_updated' AND target_id = %s ORDER BY id",
            rid,
        )
        assert [
            (None if t is None else str(t), b["status"], a["status"]) for t, _, b, a, _ in rows
        ] == [
            (w.tenant, "open", "contacted"),
            (None, "open", "contacted"),
            (w.tenant, "contacted", "closed"),
            (None, "contacted", "closed"),
        ]
        for tenant_id, actor_type, before, after, user_agent in rows:
            assert actor_type == "staff"
            if tenant_id is not None:
                written = json.dumps([before, after, user_agent])
                assert staff_email not in written and "closedByEmail" not in written
        # What the workspace's admin reads: the staff actor, the status and the item, exactly.
        log = await client.get(f"/v1/tenants/{w.tenant}/audit-log", headers=w.headers)
        assert log.status_code == 200, log.text
        shown = [e for e in log.json()["entries"] if e["action"] == "costmap.build_request_updated"]
        item = {"groupId": group, "workloadId": wl, "itemId": "ecs_fargate/x86_64"}
        assert [(e["targetId"], e["before"], e["after"]) for e in shown] == [
            (rid, {"status": "contacted"}, {"status": "closed", **item}),
            (rid, {"status": "open"}, {"status": "contacted", **item}),
        ]
        for e in shown:
            assert e["actor"]["type"] == "staff" and e["actor"]["email"] == staff_email
            assert e["occurredAt"]
            payload = json.dumps([e["before"], e["after"]])
            for absent in (
                "closed_by_email",
                "closedByEmail",
                "closedAt",
                "closed_at",
                "contactedAt",
                "contacted_at",
                "note",
                staff_email,
            ):
                assert absent not in payload, absent
    finally:
        clear(owner_sql, w)


LOCK_WAITERS = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = 'cloudoptics_app' AND wait_event_type = 'Lock'"
)


async def test_times_are_when_the_change_is_made_not_when_its_request_began(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
    database: dict[str, str],
) -> None:
    """0096 review: each time is the changing statement's (``statement_timestamp()``), not its
    transaction's start (``now()``). A change that waited for the request's row lock records the
    moment it was made, so a close that queued behind the contact can't predate it."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        rid = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()["id"]
        staff = await login(staff_email, mfa=True)
        owner = database["owner"].replace("postgresql+psycopg://", "postgresql://", 1)
        released: dict[str, Any] = {}
        for status_ in ("contacted", "closed"):
            # ``watch`` outside the lock's transaction: pg_stat_activity is read once per
            # transaction.
            with psycopg.connect(owner) as hold, psycopg.connect(owner, autocommit=True) as watch:
                hold.execute("SELECT 1 FROM map_build_request WHERE id = %s FOR UPDATE", (rid,))
                change = asyncio.ensure_future(
                    client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": status_})
                )
                for _ in range(300):  # the change reaches the row lock and waits on it
                    await asyncio.sleep(0.1)
                    waiting = watch.execute(LOCK_WAITERS).fetchone()
                    if waiting is not None and waiting[0] > 0:
                        break
                assert not change.done()
                [(released[status_],)] = watch.execute("SELECT clock_timestamp()").fetchall()
                hold.commit()
            r = await change
            assert r.status_code == 200, r.text
        contacted_at, closed_at, _ = times(owner_sql, rid)
        assert contacted_at >= released["contacted"]
        assert closed_at >= released["closed"] > contacted_at
    finally:
        clear(owner_sql, w)


async def test_staff_list_order(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """#199 review 5: the working list oldest first; closed requests newest first, so the
    latest aren't crowded out past the list's limit."""
    w, group, contexts, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        await write_report(
            w.tenant, group, advise_move(plan), contexts, at=DAY1 + timedelta(hours=2)
        )
        older = (
            await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        ).json()["id"]
        newer = (await ask(client, w.headers, w.tenant, group, move_workload(plan), MOVE)).json()[
            "id"
        ]
        owner_sql(
            "UPDATE map_build_request SET requested_at = requested_at - interval '1 hour' "
            "WHERE id = %s",
            older,
        )
        staff = await login(staff_email, mfa=True)
        mine = {older, newer}

        async def listed(**params: str) -> list[str]:
            r = await client.get(STAFF, headers=staff, params=params)
            assert r.status_code == 200, r.text
            return [x["id"] for x in r.json() if x["id"] in mine]

        assert await listed() == [older, newer]
        assert await listed(status="open") == [older, newer]
        for rid in (older, newer):
            r = await client.patch(f"{STAFF}/{rid}", headers=staff, json={"status": "closed"})
            assert r.status_code == 200, r.text
        assert await listed(status="closed") == [newer, older]
        assert await listed() == []
    finally:
        clear(owner_sql, w)


async def test_build_requests_404_when_deploy_off_or_other_tenant(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wl = web_workload(plan)
        # Another workspace's admin, on their own workspace with this group's id: not found.
        other_headers = await login()
        other = (await create_tenant(client, other_headers))["id"]
        monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", f"{w.tenant},{other}")
        r = await ask(client, other_headers, other, group, wl, "ecs_fargate/x86_64")
        assert r.status_code == 404
        r = await client.get(path(other, group, "/build-requests"), headers=other_headers)
        assert r.status_code == 404
        assert requests(owner_sql, group) == []
        # Deployment advice off: the S5b 404, for customers and staff.
        rid = (await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")).json()["id"]
        monkeypatch.setattr(get_settings(), "costmap_deploy", False)
        r = await ask(client, w.headers, w.tenant, group, wl, "ecs_fargate/x86_64")
        assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
        r = await client.get(path(w.tenant, group, "/build-requests"), headers=w.headers)
        assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
        staff = await login(staff_email, mfa=True)
        for method, url, body in (
            ("GET", STAFF, None),
            ("GET", f"{STAFF}/{rid}", None),
            ("PATCH", f"{STAFF}/{rid}", {"status": "contacted"}),
        ):
            r = await client.request(method, url, headers=staff, json=body)
            assert (r.status_code, r.json()) == (404, NOT_AVAILABLE), (method, url)
    finally:
        clear(owner_sql, w)
