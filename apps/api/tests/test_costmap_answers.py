"""The four questions per confirmed application (cost map stage 2 Task 9; ADR-023 section 4).

PUT /v1/tenants/{t}/map/applications/{g}/answers stores what is given (a missing or null field
means "not answered yet"), only for confirmed, non-shared groups, for members and admins. The
client sends the ``answeredAt`` it loaded (null before the first answers): 409 when it moved.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from test_connect_invites import admin_email, gcp, link_token, opened, outbox, send  # noqa: F401
from test_costmap_group_routes import Built, act, built, detail, group, listing
from test_costmap_routes import as_role
from test_ingestion import connected

ALL = {
    "live": "live",
    "downtime": "hours",
    "sensitivity": "personal",
    "busiest": "business_hours",
    "busiestTz": "Europe/London",
    "answeredAt": None,
}
ENUMS = ("live", "downtime", "sensitivity", "busiest", "busiestTz")


async def confirmed(client: AsyncClient, login, owner_sql) -> tuple[Built, dict]:  # type: ignore[no-untyped-def]
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    r = await act(client, w, web["id"], "confirm", {"version": web["version"]})
    assert r.status_code == 200, r.text
    return w, r.json()


def answers_path(w: Built, gid: str) -> str:
    return f"{w.base}/applications/{gid}/answers"


async def test_answers_stored_and_editable(client: AsyncClient, login, owner_sql) -> None:
    w, g = await confirmed(client, login, owner_sql)
    r = await client.put(answers_path(w, g["id"]), headers=w.headers, json=ALL)
    assert r.status_code == 200, r.text
    got = r.json()
    assert {k: got[k] for k in ENUMS} == {k: ALL[k] for k in ENUMS}
    assert got["complete"] is True and got["answeredAt"]
    d = await detail(client, w, g["id"])
    assert d["answers"]["sensitivity"] == "personal" and d["answered"] is True
    assert group(await listing(client, w), "web")["answered"] is True
    # Edited later: the busiest time changes and the time zone goes with it.
    later = {
        **ALL,
        "busiest": "evenings",
        "busiestTz": None,
        "downtime": "minutes",
        "answeredAt": got["answeredAt"],
    }
    r = await client.put(answers_path(w, g["id"]), headers=w.headers, json=later)
    assert r.status_code == 200, r.text
    assert (r.json()["busiest"], r.json()["busiestTz"], r.json()["downtime"]) == (
        "evenings",
        None,
        "minutes",
    )
    [(by,)] = owner_sql("SELECT answered_by FROM map_group_answer WHERE group_id = %s", g["id"])
    assert by is not None


async def test_partial_answers_allowed_complete_false(
    client: AsyncClient, login, owner_sql
) -> None:
    w, g = await confirmed(client, login, owner_sql)
    body = {"live": "pre_launch", "answeredAt": None}
    r = await client.put(answers_path(w, g["id"]), headers=w.headers, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["complete"] is False
    assert (r.json()["live"], r.json()["downtime"]) == ("pre_launch", None)
    assert group(await listing(client, w), "web")["answered"] is False
    # Null means "not answered yet" too: a stored answer can be taken back.
    body = {"live": None, "answeredAt": r.json()["answeredAt"]}
    r = await client.put(answers_path(w, g["id"]), headers=w.headers, json=body)
    assert r.json()["live"] is None


async def test_business_hours_requires_valid_tz(client: AsyncClient, login, owner_sql) -> None:
    w, g = await confirmed(client, login, owner_sql)
    path = answers_path(w, g["id"])
    for body in (
        {"busiest": "business_hours", "answeredAt": None},
        {"busiest": "business_hours", "busiestTz": "Mars/Olympus", "answeredAt": None},
        {"busiest": "business_hours", "busiestTz": "", "answeredAt": None},
        {"live": "live"},  # no answeredAt: the precondition is required
    ):
        r = await client.put(path, headers=w.headers, json=body)
        assert r.status_code == 422, body
    for body in (
        {"live": "maybe"},
        {"downtime": "forever"},
        {"sensitivity": "secret"},
        {"busiest": "weekends"},
        {"live": "live", "owner": "me"},  # unknown field (S19)
    ):
        assert (await client.put(path, headers=w.headers, json=body)).status_code == 422, body
    lagos = {"busiest": "business_hours", "busiestTz": "Africa/Lagos", "answeredAt": None}
    ok = await client.put(path, headers=w.headers, json=lagos)
    assert ok.status_code == 200 and ok.json()["busiestTz"] == "Africa/Lagos"
    # A time zone without business hours is not kept.
    evenings = {"busiest": "evenings", "busiestTz": "UTC", "answeredAt": ok.json()["answeredAt"]}
    r = await client.put(path, headers=w.headers, json=evenings)
    assert r.json()["busiestTz"] is None
    assert owner_sql("SELECT count(*) FROM map_group_answer WHERE group_id = %s", g["id"]) == [(1,)]


async def test_answers_only_for_confirmed_non_shared(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    for name in ("web", next(g["name"] for g in entry["groups"] if g["shared"])):
        g = group(entry, name)
        body = {"live": "live", "answeredAt": None}
        r = await client.put(answers_path(w, g["id"]), headers=w.headers, json=body)
        assert r.status_code == 409, name
    batch = group(entry, "batch")
    await act(client, w, batch["id"], "reject", {"version": batch["version"]})
    body = {"live": "live", "answeredAt": None}
    r = await client.put(answers_path(w, batch["id"]), headers=w.headers, json=body)
    assert r.status_code == 409
    assert owner_sql("SELECT count(*) FROM map_group_answer WHERE tenant_id = %s", w.tenant) == [
        (0,)
    ]


async def test_viewer_cannot_answer(client: AsyncClient, login, owner_sql) -> None:
    w, g = await confirmed(client, login, owner_sql)
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    r = await client.put(answers_path(w, g["id"]), headers=viewer, json=ALL)
    assert r.status_code == 403
    member = await as_role(client, login, owner_sql, w.tenant, "member")
    r = await client.put(answers_path(w, g["id"]), headers=member, json=ALL)
    assert r.status_code == 200


async def test_cross_tenant_answers_404(client: AsyncClient, login, owner_sql) -> None:
    w, g = await confirmed(client, login, owner_sql)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    own = f"/v1/tenants/{tenant_b}/map/applications/{g['id']}/answers"
    assert (await client.put(own, headers=headers_b, json=ALL)).status_code == 404
    assert (
        await client.put(answers_path(w, g["id"]), headers=headers_b, json=ALL)
    ).status_code == 404
    missing = answers_path(w, str(uuid.uuid4()))
    assert (await client.put(missing, headers=w.headers, json=ALL)).status_code == 404
    assert owner_sql("SELECT count(*) FROM map_group_answer WHERE group_id = %s", g["id"]) == [(0,)]


async def test_answers_audited(client: AsyncClient, login, owner_sql) -> None:
    w, g = await confirmed(client, login, owner_sql)
    path = answers_path(w, g["id"])
    first = await client.put(path, headers=w.headers, json={"live": "live", "answeredAt": None})
    at = first.json()["answeredAt"]
    assert (await client.put(path, headers=w.headers, json={**ALL, "answeredAt": at})).is_success
    rows = owner_sql(
        "SELECT before, after, target_id FROM audit_log WHERE tenant_id = %s "
        "AND action = 'map.answers_changed' ORDER BY id",
        w.tenant,
    )
    assert len(rows) == 2
    first, second = rows
    assert first[0] is None and first[1]["live"] == "live" and first[2] == g["id"]
    assert second[0]["live"] == "live" and second[0]["downtime"] is None
    assert second[1] == {
        "live": "live",
        "downtime": "hours",
        "sensitivity": "personal",
        "busiest": "business_hours",
        "complete": True,
    }  # enums only


async def test_answers_survive_unconfirm_and_regroup(client: AsyncClient, login, owner_sql) -> None:
    w, g = await confirmed(client, login, owner_sql)
    await client.put(answers_path(w, g["id"]), headers=w.headers, json=ALL)
    r = await act(client, w, g["id"], "restore", {"version": g["version"]})
    assert r.status_code == 200 and r.json()["answers"]["live"] == "live"
    # A regroup (a settings change) and confirming again keep them.
    keys = {"appTagKeys": ["app"], "envTagKeys": ["env"]}
    assert (await client.put(f"{w.base}/settings", headers=w.headers, json=keys)).status_code == 200
    d = await detail(client, w, g["id"])
    r = await act(client, w, g["id"], "confirm", {"version": d["version"]})
    expected = {k: v for k, v in ALL.items() if k != "answeredAt"}
    assert r.json()["answers"] == {**r.json()["answers"], **expected, "complete": True}


@pytest.mark.usefixtures("gcp")
async def test_answers_not_reachable_with_invite_session(
    client: AsyncClient, login, owner_sql, request: pytest.FixtureRequest
) -> None:
    tenant, _, owner = await connected(client, login, owner_sql)
    box = request.getfixturevalue("outbox")
    to = admin_email()
    assert (await send(client, tenant, owner, to, "gcp")).status_code == 201
    link = link_token(box, to)
    session, _ = await opened(client, box, to)
    raw = session["Authorization"].split(" ", 1)[1]
    path = f"/v1/tenants/{tenant}/map/applications/{uuid.uuid4()}/answers"
    for headers in (
        session,
        {"Authorization": f"Bearer {raw}"},
        {"Authorization": f"Bearer {link}"},
    ):
        r = await client.put(path, headers=headers, json=ALL)
        assert r.status_code in (401, 403)


async def test_answers_refused_when_someone_else_saved_first(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review finding 6: the answeredAt the client loaded is a precondition."""
    w, g = await confirmed(client, login, owner_sql)
    path = answers_path(w, g["id"])
    first = await client.put(path, headers=w.headers, json={"live": "live", "answeredAt": None})
    assert first.status_code == 200
    # A second person, still on the empty form, saves: refused, nothing changes.
    r = await client.put(path, headers=w.headers, json={"live": "not_used", "answeredAt": None})
    assert r.status_code == 409
    assert r.json()["title"] == "These answers changed. Reload to see the latest."
    stale = "2020-01-01T00:00:00Z"
    r = await client.put(path, headers=w.headers, json={"live": "not_used", "answeredAt": stale})
    assert r.status_code == 409
    kept = owner_sql("SELECT live FROM map_group_answer WHERE group_id = %s", g["id"])
    assert kept == [("live",)]
    at = first.json()["answeredAt"]
    r = await client.put(path, headers=w.headers, json={"live": "not_used", "answeredAt": at})
    assert r.status_code == 200 and r.json()["live"] == "not_used"


async def test_legacy_time_zone_names_are_accepted(client: AsyncClient, login, owner_sql) -> None:
    """Review finding 12: the IANA list comes from the tzdata package (Windows has no system
    zone files), legacy aliases included."""
    w, g = await confirmed(client, login, owner_sql)
    body = {"busiest": "business_hours", "busiestTz": "Asia/Calcutta", "answeredAt": None}
    r = await client.put(answers_path(w, g["id"]), headers=w.headers, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["busiestTz"] == "Asia/Calcutta"
