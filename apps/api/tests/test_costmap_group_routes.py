"""Application group routes (cost map stage 2 Task 7; ADR-023 sections 4 and 9).

Each test stores a fixture account (the real collectors' output, ``costmap_accounts``) as a
snapshot of a real connection, builds it (``build.derive_snapshot``) and then works through
the HTTP routes as the workspace's people would: list, detail, confirm, edit, reject, restore,
merge, create and settings. Roles (S20), another workspace (S18), unknown fields (S19), stale
versions (S21) and connect-invite sessions are refused. The last test writes the response
captures the web types are checked against.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from costmap_accounts import ACCOUNT, REGION, account
from httpx import AsyncClient
from test_connect_invites import admin_email, gcp, link_token, opened, outbox, send  # noqa: F401
from test_costmap_build import named, stored
from test_costmap_routes import as_role
from test_ingestion import connected

from cloudoptics.costmap import build
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.costmap.gate import GateRow, exit_gate
from cloudoptics.costmap.model import MapNodeRecord, node_id
from cloudoptics.platform.db import get_sessionmaker, scope

AUDITED = (
    "SELECT action, after FROM audit_log WHERE tenant_id = %s AND action LIKE 'map.%%' ORDER BY id"
)
WEB_FIXTURES = Path(__file__).resolve().parents[3] / "apps" / "web" / "src" / "api" / "__fixtures__"
CHANGED = "This group changed. Reload to see the latest."


@dataclass
class Built:
    tenant: str
    connection: str
    headers: dict[str, str]
    snapshot: uuid.UUID

    @property
    def base(self) -> str:
        return f"/v1/tenants/{self.tenant}/map"


async def built(
    client: AsyncClient,
    login,
    owner_sql,
    name: str = "messy",
    nodes: list[MapNodeRecord] | None = None,
) -> Built:  # type: ignore[no-untyped-def]
    """A connection with the map on, one built snapshot of a fixture account, an admin's headers."""
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", connection)
    snap = await stored(uuid.UUID(tenant), uuid.UUID(connection), name, nodes or [])
    assert await build.derive_snapshot(uuid.UUID(tenant), snap) == "built"
    return Built(tenant, connection, headers, snap)


async def listing(client: AsyncClient, w: Built, query: str = "") -> dict[str, Any]:
    r = await client.get(f"{w.base}/applications{query}", headers=w.headers)
    assert r.status_code == 200, r.text
    [entry] = r.json()
    assert entry["connectionId"] == w.connection
    return entry


def group(entry: dict[str, Any], name: str) -> dict[str, Any]:
    [found] = [g for g in entry["groups"] if g["name"] == name]
    return found


async def detail(client: AsyncClient, w: Built, gid: str) -> dict[str, Any]:
    r = await client.get(f"{w.base}/applications/{gid}", headers=w.headers)
    assert r.status_code == 200, r.text
    return r.json()


async def act(
    client: AsyncClient, w: Built, gid: str, action: str, body: dict[str, Any] | None = None
) -> Any:
    return await client.post(f"{w.base}/applications/{gid}/{action}", headers=w.headers, json=body)


def messy(name: str) -> str:
    return named(account("messy").nodes, name).node_id


# --- list and detail ------------------------------------------------------------------------


async def test_list_hides_rejected_and_stale_suggestions(
    client: AsyncClient, login, owner_sql
) -> None:
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    assert entry["build"]["state"] == "ready" and entry["build"]["builtAt"]
    assert entry["snapshotId"] == str(w.snapshot)
    names = {g["name"] for g in entry["groups"]}
    assert {"web", "admin-alb", "batch", "shop-dev"} <= names
    shared = [g for g in entry["groups"] if g["shared"]]
    assert len(shared) == 1 and shared[0]["status"] == "confirmed"
    web = group(entry, "web")
    assert (web["status"], web["signal"], web["current"], web["memberCount"]) == (
        "suggested",
        "component",
        True,
        9,
    )
    assert entry["notInApplication"] == [{"accountId": ACCOUNT, "region": REGION, "count": 4}]
    # Rejected: only with include=rejected.
    assert (
        await act(client, w, web["id"], "reject", {"version": web["version"]})
    ).status_code == 200
    entry = await listing(client, w)
    assert "web" not in {g["name"] for g in entry["groups"]}
    rejected = group(await listing(client, w, "?include=rejected"), "web")
    assert rejected["status"] == "rejected"
    # A suggestion the newest snapshot no longer produces (and nobody edited) is left out.
    batch = group(entry, "batch")
    owner_sql("UPDATE map_group SET last_seen_snapshot_id = NULL WHERE id = %s", batch["id"])
    owner_sql("DELETE FROM map_membership WHERE group_id = %s", batch["id"])
    entry = await listing(client, w)
    assert "batch" not in {g["name"] for g in entry["groups"]}
    owner_sql("UPDATE map_group SET edited = true WHERE id = %s", batch["id"])
    kept = group(await listing(client, w), "batch")
    assert (kept["current"], kept["memberCount"]) == (False, 0)


async def test_list_build_states(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", connection)
    path = f"/v1/tenants/{tenant}/map/applications"
    [entry] = (await client.get(path, headers=headers)).json()
    assert entry["build"] == {"state": "none", "builtAt": None} and entry["groups"] == []
    snap = await stored(uuid.UUID(tenant), uuid.UUID(connection), "three_tier")
    [entry] = (await client.get(path, headers=headers)).json()
    assert entry["build"]["state"] == "pending" and entry["groups"] == []
    owner_sql("UPDATE map_snapshot SET build_error = 'RuntimeError' WHERE id = %s", str(snap))
    [entry] = (await client.get(path, headers=headers)).json()
    assert entry["build"]["state"] == "stale"
    assert await build.derive_snapshot(uuid.UUID(tenant), snap) == "built"
    [entry] = (await client.get(path, headers=headers)).json()
    assert entry["build"]["state"] == "ready" and len(entry["groups"]) == 1
    owner_sql("UPDATE map_snapshot SET graph_version = 'g0' WHERE id = %s", str(snap))
    [entry] = (await client.get(path, headers=headers)).json()
    assert entry["build"]["state"] == "stale" and len(entry["groups"]) == 1
    # The map turned off: the connection is not listed.
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", connection)
    assert (await client.get(path, headers=headers)).json() == []


async def test_detail_members_with_reasons_and_edges(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    d = await detail(client, w, web["id"])
    assert d["source"] == "web-alb" and d["truncated"] is False
    members = {m["nodeId"]: m for m in d["members"]}
    alb = members[messy("web-alb")]
    assert (alb["kind"], alb["name"], alb["role"]) == ("alb", "web-alb", "member")
    assert alb["reason"].startswith("connected via load balancer")
    assert all(":" not in m["shortId"] for m in d["members"])  # never an ARN
    web_1 = members[messy("web-1")]
    assert web_1["region"] == REGION and web_1["az"]
    assert web_1["subnetType"] in ("public", "private", "isolated")
    uses = [m for m in d["members"] if m["role"] == "shared_use"]
    assert uses and all(m["reason"].startswith("uses") for m in uses)
    kinds = {(e["kind"], e["provenance"]) for e in d["edges"]}
    assert ("targets", "config") in kinds
    inferred = [e for e in d["edges"] if e["provenance"] == "inferred"]
    assert inferred and all(e["kind"] == "uses" and e["confidence"] for e in inferred)
    assert all(e["evidence"].startswith("inferred:") for e in inferred)  # names its rule (S22)
    ids = set(members)
    assert all(e["src"] in ids and e["dst"] in ids for e in d["edges"])
    items = [c["item"] for c in d["couldntSee"]]
    assert "Actual traffic between resources" in items
    # Stage 4: a fixed line only for a kind the application has.
    has_lambda = any(m["kind"] == "lambda" for m in d["members"])
    assert ("Lambda VPC placement" in items) == has_lambda
    assert "Subnet types" not in items
    assert d["answers"] is None and d["linked"] == []
    assert {a["nodeId"] for a in d["addable"]} and all(a["nodeId"] not in ids for a in d["addable"])


async def test_detail_says_subnet_types_couldnt_check(
    client: AsyncClient, login, owner_sql
) -> None:
    w = await built(client, login, owner_sql)
    owner_sql("UPDATE map_node SET subnet_type = NULL WHERE snapshot_id = %s", str(w.snapshot))
    d = await detail(client, w, group(await listing(client, w), "web")["id"])
    assert "unknown" in {m["subnetType"] for m in d["members"]}
    assert "Subnet types" in [c["item"] for c in d["couldntSee"]]


async def test_detail_reads_stored_also_matches_and_low_confidence(
    client: AsyncClient, login, owner_sql
) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    other = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, confirmed_at, edited) VALUES (%s, %s, %s, %s, 'Elsewhere', 'manual', "
        "'{\"schema\": 1, \"match\": {}}', 'confirmed', now(), true)",
        other,
        w.tenant,
        w.connection,
        f"manual:{other}",
    )
    # Stored, never recomputed: the detail shows exactly what map_membership holds.
    owner_sql(
        "UPDATE map_membership SET also_matches = ARRAY[%s]::uuid[] WHERE group_id = %s "
        "AND node_id = %s",
        other,
        web["id"],
        messy("web-1"),
    )
    owner_sql(
        "UPDATE map_membership SET confidence = 'low' WHERE group_id = %s AND role = 'shared_use'",
        web["id"],
    )
    d = await detail(client, w, web["id"])
    [m] = [m for m in d["members"] if m["nodeId"] == messy("web-1")]
    assert m["alsoMatches"] == [{"id": other, "name": "Elsewhere"}]
    assert {m["confidence"] for m in d["members"] if m["role"] == "shared_use"} == {"low"}


async def test_detail_truncates_at_2000(client: AsyncClient, login, owner_sql) -> None:
    nodes = list(account("three_tier").nodes)
    one = next(n for n in nodes if n.kind == "ec2_instance")
    extra = [
        replace(
            one,
            node_id=node_id(ACCOUNT, REGION, f"i-{i:017x}"),
            native_id=f"i-{i:017x}",
            arn=None,
            name=None,
            cfn_stack=None,
            tags={"app": "big"},
        )
        for i in range(2001)
    ]
    w = await built(client, login, owner_sql, "three_tier", [*nodes, *extra])
    big = group(await listing(client, w), "big")
    assert big["memberCount"] == 2001
    d = await detail(client, w, big["id"])
    assert d["truncated"] is True and len(d["members"]) == 2000


async def test_linked_environments(client: AsyncClient, login, owner_sql) -> None:
    from test_costmap_build import run

    acct = account("serverless")
    nodes = list(acct.nodes)
    plain = run(nodes, acct.coverage)
    in_tag = sorted(m.node_id for m in plain.members if m.group_key == "tag:app=orders|env=prod")
    dev = next(n for n in nodes if n.node_id == in_tag[0])
    changed = [n if n is not dev else replace(n, tags={**n.tags, "env": "dev"}) for n in nodes]
    w = await built(client, login, owner_sql, "serverless", changed)
    entry = await listing(client, w)
    prod = group(entry, "orders (prod)")
    d = await detail(client, w, prod["id"])
    assert [(x["name"], x["env"]) for x in d["linked"]] == [("orders (dev)", "dev")]


# --- confirm, edit, reject, restore -------------------------------------------------------


async def test_confirm_without_edit_records_true(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    r = await act(client, w, web["id"], "confirm", {"version": web["version"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["status"], d["confirmedWithoutEdit"], d["version"]) == (
        "confirmed",
        True,
        web["version"] + 1,
    )
    [(baseline, by)] = owner_sql(
        "SELECT baseline, confirmed_by FROM map_group WHERE id = %s", web["id"]
    )
    assert set(baseline) == {m["nodeId"] for m in d["members"] if m["role"] == "member"}
    assert by is not None
    assert d["newSinceConfirmed"] == 0 and d["goneSinceConfirmed"] == 0
    # A second confirm: the group is no longer a suggestion.
    again = await act(client, w, web["id"], "confirm", {"version": d["version"]})
    assert again.status_code == 409


async def test_rename_then_confirm_records_false(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    path = f"{w.base}/applications/{web['id']}"
    r = await client.patch(
        path, headers=w.headers, json={"version": web["version"], "name": "Shop"}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["edited"], r.json()["suggestedName"]) == (
        "Shop",
        True,
        "web",
    )
    r = await act(client, w, web["id"], "confirm", {"version": r.json()["version"]})
    assert r.json()["confirmedWithoutEdit"] is False


async def test_include_exclude_then_confirm_records_false(
    client: AsyncClient, login, owner_sql
) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    d = await detail(client, w, web["id"])
    add = d["addable"][0]["nodeId"]
    drop = messy("web-2")
    path = f"{w.base}/applications/{web['id']}"
    body = {"version": web["version"], "include": [add], "exclude": [drop]}
    r = await client.patch(path, headers=w.headers, json=body)
    assert r.status_code == 200, r.text
    d = r.json()
    held = {m["nodeId"]: m for m in d["members"] if m["role"] == "member"}
    assert add in held and held[add]["reason"] == "included by you"
    assert drop not in held
    assert (d["include"], d["exclude"]) == ([add], [drop])
    r = await act(client, w, web["id"], "confirm", {"version": d["version"]})
    assert r.json()["confirmedWithoutEdit"] is False
    # Including it again takes it off the exclude list.
    r = await client.patch(
        path, headers=w.headers, json={"version": r.json()["version"], "include": [drop]}
    )
    assert drop in {m["nodeId"] for m in r.json()["members"]} and r.json()["exclude"] == []
    # Nodes that are not in the newest snapshot, or are structure (a security group): 409.
    sg = next(n for n in account("messy").nodes if n.kind == "security_group").node_id
    for bad in ("111122223333:us-east-1:i-nothere", sg):
        r2 = await client.patch(
            path, headers=w.headers, json={"version": r.json()["version"], "include": [bad]}
        )
        assert r2.status_code == 409, bad


async def test_acknowledge_is_not_an_edit(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    d = (await act(client, w, web["id"], "confirm", {"version": web["version"]})).json()
    # The next map has a node the customer did not see when confirming.
    owner_sql(
        "UPDATE map_group SET baseline = array_remove(baseline, %s) WHERE id = %s",
        messy("web-1"),
        web["id"],
    )
    entry = await listing(client, w)
    assert group(entry, "web")["newSinceConfirmed"] == 1
    d = await detail(client, w, web["id"])
    assert [m["nodeId"] for m in d["members"] if m["newSinceConfirmed"]] == [messy("web-1")]
    path = f"{w.base}/applications/{web['id']}"
    r = await client.patch(
        path, headers=w.headers, json={"version": d["version"], "acknowledge": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["newSinceConfirmed"] == 0
    [(edited, cwe)] = owner_sql(
        "SELECT edited, confirmed_without_edit FROM map_group WHERE id = %s", web["id"]
    )
    assert (edited, cwe) == (False, True)
    # Only a confirmed group has anything to mark as seen.
    other = group(entry, "batch")
    r = await client.patch(
        f"{w.base}/applications/{other['id']}",
        headers=w.headers,
        json={"version": other["version"], "acknowledge": True},
    )
    assert r.status_code == 409


async def test_patch_past_the_include_limit_is_422_and_keeps_the_rules(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review finding 2: the new rules are validated as a whole (MAX_NODES), never saved past it."""
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    d = await detail(client, w, web["id"])
    stale = [f"111122223333:{REGION}:i-gone{i:04d}" for i in range(499)]
    rules = {"match": {"component_seed": messy("web-alb")}, "include": stale}
    owner_sql("UPDATE map_group SET rules = %s::jsonb WHERE id = %s", json.dumps(rules), web["id"])
    adds = [n["nodeId"] for n in d["addable"][:2]]
    path = f"{w.base}/applications/{web['id']}"
    body = {"version": web["version"], "include": adds}
    r = await client.patch(path, headers=w.headers, json=body)
    assert r.status_code == 422, r.text
    [(kept,)] = owner_sql("SELECT rules FROM map_group WHERE id = %s", web["id"])
    assert kept == rules


async def test_patch_of_unreadable_rules_is_409_and_never_empties_them(
    client: AsyncClient, login, owner_sql
) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    broken = {"match": {"component_seed": messy("web-alb")}, "include": ["x"] * 501}
    owner_sql("UPDATE map_group SET rules = %s::jsonb WHERE id = %s", json.dumps(broken), web["id"])
    path = f"{w.base}/applications/{web['id']}"
    r = await client.patch(path, headers=w.headers, json={"version": web["version"], "name": "N"})
    assert r.status_code == 409, r.text
    [(kept, name)] = owner_sql("SELECT rules, name FROM map_group WHERE id = %s", web["id"])
    assert (kept, name) == (broken, "web")


async def test_patch_cleans_stale_ids_but_never_adds_one(
    client: AsyncClient, login, owner_sql
) -> None:
    """An id no longer in the map can be taken off the include or exclude list (and is not put on
    the other); it cannot be added. Another connection's resource is not in this map either."""
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    gone_in, gone_out = f"111122223333:{REGION}:i-gonein", f"111122223333:{REGION}:i-goneout"
    rules = {
        "match": {"component_seed": messy("web-alb")},
        "include": [gone_in],
        "exclude": [gone_out],
    }
    owner_sql("UPDATE map_group SET rules = %s::jsonb WHERE id = %s", json.dumps(rules), web["id"])
    path = f"{w.base}/applications/{web['id']}"
    body = {"version": web["version"], "exclude": [gone_in], "include": [gone_out]}
    r = await client.patch(path, headers=w.headers, json=body)
    assert r.status_code == 200, r.text
    assert (r.json()["include"], r.json()["exclude"]) == ([], [])
    version = r.json()["version"]
    elsewhere = next(
        n.node_id
        for n in account("serverless").nodes
        if n.kind == "lambda" and n.node_id not in {m.node_id for m in account("messy").nodes}
    )
    for bad in (gone_in, elsewhere):
        r = await client.patch(path, headers=w.headers, json={"version": version, "include": [bad]})
        assert r.status_code == 409, bad
        r = await client.patch(path, headers=w.headers, json={"version": version, "exclude": [bad]})
        assert r.status_code == 409, bad
    create = {"connectionId": w.connection, "name": "X", "nodeIds": [elsewhere]}
    r = await client.post(f"{w.base}/applications", headers=w.headers, json=create)
    assert r.status_code == 409


async def test_patch_with_stale_version_is_409(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    path = f"{w.base}/applications/{web['id']}"
    ok = await client.patch(path, headers=w.headers, json={"version": web["version"], "name": "A"})
    assert ok.status_code == 200
    stale = await client.patch(
        path, headers=w.headers, json={"version": web["version"], "name": "B"}
    )
    assert (stale.status_code, stale.json()["title"]) == (409, CHANGED)
    for action in ("confirm", "reject"):
        r = await act(client, w, web["id"], action, {"version": web["version"]})
        assert (r.status_code, r.json()["title"]) == (409, CHANGED)
    [(name,)] = owner_sql("SELECT name FROM map_group WHERE id = %s", web["id"])
    assert name == "A"


async def test_a_failed_build_never_blocks_decisions(client: AsyncClient, login, owner_sql) -> None:
    """Review finding 3: when the newest snapshot's build failed, decisions regroup the newest
    built one (what the screens show); the failed one is rebuilt by the hourly re-check. With no
    built snapshot at all the refusal says the grouping failed, not that it is still running."""
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    newer = await stored(uuid.UUID(w.tenant), uuid.UUID(w.connection), "messy")
    owner_sql(
        "UPDATE map_snapshot SET build_error = 'RuntimeError', build_attempts = 3, "
        "build_attempted_version = 'g1' WHERE id = %s",
        newer,
    )
    r = await act(client, w, web["id"], "confirm", {"version": web["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "confirmed" and r.json()["memberCount"] == web["memberCount"]
    [(n,)] = owner_sql(
        "SELECT count(*) FROM map_membership WHERE snapshot_id = %s AND group_id = %s "
        "AND role = 'member'",
        w.snapshot,
        web["id"],
    )
    assert n == web["memberCount"]
    # Still building (no error yet): wait for it.
    owner_sql("UPDATE map_snapshot SET build_error = NULL WHERE id = %s", newer)
    r = await act(client, w, web["id"], "restore", {"version": r.json()["version"]})
    assert r.status_code == 409 and "still grouping" in r.json()["title"]
    # Failed, and nothing built before it.
    owner_sql("UPDATE map_snapshot SET build_error = 'RuntimeError' WHERE id = %s", newer)
    owner_sql("UPDATE map_snapshot SET graph_version = NULL WHERE id = %s", w.snapshot)
    r = await act(client, w, web["id"], "restore", {"version": web["version"] + 1})
    assert r.status_code == 409
    assert r.json()["title"] == (
        "We could not group this account's latest map. We try again every hour."
    )


async def test_reject_then_restore(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    held = {
        m["nodeId"]
        for m in (await detail(client, w, web["id"]))["members"]
        if m["role"] == "member"
    }
    r = await act(client, w, web["id"], "reject", {"version": web["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected" and r.json()["members"] == []
    [(baseline, by)] = owner_sql(
        "SELECT baseline, rejected_by FROM map_group WHERE id = %s", web["id"]
    )
    assert set(baseline) == held and by is not None  # what it held when rejected
    entry = await listing(client, w)
    assert entry["notInApplication"][0]["count"] > 4  # its nodes fell through
    r = await act(client, w, web["id"], "restore", {"version": r.json()["version"]})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "suggested" and r.json()["memberCount"] == len(held)
    # A confirmed group cannot be rejected directly.
    r = await act(client, w, web["id"], "confirm", {"version": r.json()["version"]})
    r = await act(client, w, web["id"], "reject", {"version": r.json()["version"]})
    assert r.status_code == 409


async def test_unconfirm_keeps_answers(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    d = (await act(client, w, web["id"], "confirm", {"version": web["version"]})).json()
    owner_sql(
        "INSERT INTO map_group_answer (group_id, tenant_id, live) VALUES (%s, %s, 'live')",
        web["id"],
        w.tenant,
    )
    r = await act(client, w, web["id"], "restore", {"version": d["version"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["status"], d["confirmedAt"], d["confirmedWithoutEdit"]) == ("suggested", None, None)
    assert d["answers"]["live"] == "live"


async def test_merge_marks_others_merged_into(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    web, admin, batch = (group(entry, n) for n in ("web", "admin-alb", "batch"))
    body = {
        "version": web["version"],
        "others": [
            {"id": admin["id"], "version": admin["version"]},
            {"id": batch["id"], "version": batch["version"]},
        ],
    }
    r = await act(client, w, web["id"], "merge", body)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["edited"] is True
    assert d["memberCount"] == web["memberCount"] + admin["memberCount"] + batch["memberCount"]
    rows = owner_sql(
        "SELECT status, merged_into FROM map_group WHERE id IN (%s, %s)", admin["id"], batch["id"]
    )
    assert rows == [("rejected", uuid.UUID(web["id"]))] * 2
    entry = await listing(client, w, "?include=rejected")
    assert group(entry, "admin-alb")["mergedInto"] == web["id"]
    # Confirming it now is not "without edit" (a merge is an edit, F2).
    r = await act(client, w, web["id"], "confirm", {"version": d["version"]})
    assert r.json()["confirmedWithoutEdit"] is False


async def test_merge_refusals(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    web, admin = group(entry, "web"), group(entry, "admin-alb")
    shared = next(g for g in entry["groups"] if g["shared"])
    ok = {"id": admin["id"], "version": admin["version"]}
    for others in (
        [{"id": admin["id"], "version": admin["version"] + 7}],  # stale
        [{"id": shared["id"], "version": shared["version"]}],  # shared
        [{"id": web["id"], "version": web["version"]}],  # itself
    ):
        r = await act(client, w, web["id"], "merge", {"version": web["version"], "others": others})
        assert r.status_code == 409, others
    # Another workspace's group cannot be merged in.
    w2 = await built(client, login, owner_sql)
    far = group(await listing(client, w2), "web")
    others = [{"id": far["id"], "version": far["version"]}]
    r = await act(client, w, web["id"], "merge", {"version": web["version"], "others": others})
    assert r.status_code == 404
    too_many = {"version": web["version"], "others": [ok] * 6}
    assert (await act(client, w, web["id"], "merge", too_many)).status_code == 422


async def test_merge_with_another_connections_group_is_404(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review findings 7 and 14: the others are checked against the target's connection before
    any group row is locked (two connections' locks are never taken together)."""
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    r = await client.post(
        f"/v1/tenants/{w.tenant}/connections", json={"awsAccountId": "444455556666"},
        headers=w.headers,
    )  # fmt: skip
    second = r.json()["connection"]["id"]
    owner_sql(
        "UPDATE cloud_connection SET status = 'healthy', map_access = 'on' WHERE id = %s", second
    )
    snap = await stored(uuid.UUID(w.tenant), uuid.UUID(second), "messy")
    assert await build.derive_snapshot(uuid.UUID(w.tenant), snap) == "built"
    [far] = owner_sql(
        "SELECT id, version FROM map_group WHERE connection_id = %s AND name = 'web'", second
    )
    others = [{"id": str(far[0]), "version": far[1]}]
    r = await act(client, w, web["id"], "merge", {"version": web["version"], "others": others})
    assert r.status_code == 404
    [(status, version)] = owner_sql("SELECT status, version FROM map_group WHERE id = %s", far[0])
    assert (status, version) == ("suggested", far[1])


async def test_merge_into_a_confirmed_group_is_an_edit(
    client: AsyncClient, login, owner_sql
) -> None:
    """Review finding 9 (F2): a merge counts as an edit, also after the target was confirmed."""
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    web, admin = group(entry, "web"), group(entry, "admin-alb")
    r = await act(client, w, web["id"], "confirm", {"version": web["version"]})
    assert r.json()["confirmedWithoutEdit"] is True
    others = [{"id": admin["id"], "version": admin["version"]}]
    r = await act(client, w, web["id"], "merge", {"version": r.json()["version"], "others": others})
    assert r.status_code == 200, r.text
    assert r.json()["confirmedWithoutEdit"] is False
    rows = owner_sql(
        "SELECT signal, status, confirmed_without_edit, merged_into FROM map_group "
        "WHERE connection_id = %s",
        w.connection,
    )
    gate = exit_gate([GateRow(*row) for row in rows])
    assert (gate.confirmed_without_edit, gate.decided) == (0, 2)


async def test_manual_group_is_confirmed_with_null_flag(
    client: AsyncClient, login, owner_sql
) -> None:
    w = await built(client, login, owner_sql)
    d = await detail(client, w, group(await listing(client, w), "web")["id"])
    picked = [a["nodeId"] for a in d["addable"][:2]]
    body = {"connectionId": w.connection, "name": "Reports", "nodeIds": picked}
    r = await client.post(f"{w.base}/applications", headers=w.headers, json=body)
    assert r.status_code == 201, r.text
    g = r.json()
    assert (g["status"], g["signal"], g["confirmedWithoutEdit"], g["name"]) == (
        "confirmed",
        "manual",
        None,
        "Reports",
    )
    assert {m["nodeId"] for m in g["members"]} == set(picked)
    [(baseline,)] = owner_sql("SELECT baseline FROM map_group WHERE id = %s", g["id"])
    assert set(baseline) == set(picked)
    # Unconfirmed, it still holds its resources (a manual group is the customer's own).
    r = await act(client, w, g["id"], "restore", {"version": g["version"]})
    assert r.json()["memberCount"] == 2
    assert group(await listing(client, w), "Reports")["current"] is True
    bad = {"connectionId": w.connection, "name": "X", "nodeIds": ["111122223333:us-east-1:i-no"]}
    assert (
        await client.post(f"{w.base}/applications", headers=w.headers, json=bad)
    ).status_code == 409
    empty = {"connectionId": w.connection, "name": "X", "nodeIds": []}
    assert (
        await client.post(f"{w.base}/applications", headers=w.headers, json=empty)
    ).status_code == 422
    other = {"connectionId": str(uuid.uuid4()), "name": "X", "nodeIds": picked}
    assert (
        await client.post(f"{w.base}/applications", headers=w.headers, json=other)
    ).status_code == 404


async def test_shared_group_actions_are_409(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    shared = next(g for g in (await listing(client, w))["groups"] if g["shared"])
    v = {"version": shared["version"]}
    for action in ("confirm", "reject", "restore"):
        assert (await act(client, w, shared["id"], action, v)).status_code == 409
    r = await client.patch(
        f"{w.base}/applications/{shared['id']}", headers=w.headers, json={**v, "name": "Mine"}
    )
    assert r.status_code == 409
    d = await detail(client, w, shared["id"])
    assert d["shared"] is True and d["members"]


async def test_viewer_cannot_confirm(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    assert (await client.get(f"{w.base}/applications", headers=viewer)).status_code == 200
    assert (
        await client.get(f"{w.base}/applications/{web['id']}", headers=viewer)
    ).status_code == 200
    body = {"version": web["version"]}
    for action in ("confirm", "reject", "restore", "merge"):
        r = await client.post(
            f"{w.base}/applications/{web['id']}/{action}", headers=viewer, json=body
        )
        assert r.status_code == 403, action
    r = await client.patch(
        f"{w.base}/applications/{web['id']}", headers=viewer, json={**body, "name": "x"}
    )
    assert r.status_code == 403
    member = await as_role(client, login, owner_sql, w.tenant, "member")
    r = await client.post(f"{w.base}/applications/{web['id']}/confirm", headers=member, json=body)
    assert r.status_code == 200


async def test_settings_admin_only_and_regroups(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql, "serverless")
    path = f"{w.base}/settings"
    viewer = await as_role(client, login, owner_sql, w.tenant, "viewer")
    got = (await client.get(path, headers=viewer)).json()
    assert got == {
        "appTagKeys": ["app", "application", "service", "project", "product"],
        "envTagKeys": ["env", "environment", "stage"],
    }
    member = await as_role(client, login, owner_sql, w.tenant, "member")
    body = {"appTagKeys": ["team"], "envTagKeys": []}
    assert (await client.put(path, headers=member, json=body)).status_code == 403
    before = {g["name"] for g in (await listing(client, w))["groups"]}
    assert "orders (prod)" in before
    r = await client.put(path, headers=w.headers, json=body)
    assert r.status_code == 200, r.text
    assert r.json() == {**body, "regrouping": 1}
    await costmap_jobs.settle()  # inline jobs: the regroup runs once the change has committed
    after = {g["name"] for g in (await listing(client, w))["groups"]}
    assert "orders (prod)" not in after
    for bad in (
        {"appTagKeys": [], "envTagKeys": []},
        {"appTagKeys": ["a" * 129], "envTagKeys": []},
        {"appTagKeys": ["app"] * 11, "envTagKeys": []},
        {"appTagKeys": ["app", "app"], "envTagKeys": []},
    ):
        assert (await client.put(path, headers=w.headers, json=bad)).status_code == 422


async def test_settings_queue_one_regroup_per_connection(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 8: the settings change queues a regroup of each mapped connection (on the
    costmap queue, sharing the connection's run lock) instead of regrouping them all inline."""
    from cloudoptics.platform.jobs import get_job_app
    from cloudoptics.platform.settings import get_settings

    w = await built(client, login, owner_sql, "serverless")
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    [name] = [n for n in get_job_app().tasks if n.endswith(costmap_jobs.REGROUP_TASK)]
    monkeypatch.setattr(costmap_jobs, "REGROUP_TASK", name)
    body = {"appTagKeys": ["team"], "envTagKeys": []}
    r = await client.put(f"{w.base}/settings", headers=w.headers, json=body)
    assert r.json() == {**body, "regrouping": 1}
    await costmap_jobs.settle()
    rows = owner_sql(
        "SELECT queue_name, queueing_lock, lock FROM procrastinate_jobs "
        "WHERE task_name = %s AND args->>'connection_id' = %s",
        name,
        w.connection,
    )
    assert rows == [("costmap", f"costmap-regroup:{w.connection}", f"costmap:{w.connection}")]
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", w.connection)
    assert "orders (prod)" in {g["name"] for g in (await listing(client, w))["groups"]}
    # The job itself (what the worker runs).
    assert await build.regroup_connection(uuid.UUID(w.tenant), uuid.UUID(w.connection))
    assert "orders (prod)" not in {g["name"] for g in (await listing(client, w))["groups"]}


async def test_settings_reach_the_visible_map_when_the_newest_build_failed(
    client: AsyncClient, login, owner_sql
) -> None:
    """Re-review A: the settings regroup falls back to the newest built snapshot, as decisions
    do (build.regroup_target), when the newest one's build failed."""
    w = await built(client, login, owner_sql, "serverless")
    newer = await stored(uuid.UUID(w.tenant), uuid.UUID(w.connection), "serverless")
    owner_sql("UPDATE map_snapshot SET build_error = 'RuntimeError' WHERE id = %s", newer)
    body = {"appTagKeys": ["team"], "envTagKeys": []}
    assert (await client.put(f"{w.base}/settings", headers=w.headers, json=body)).is_success
    await costmap_jobs.settle()
    assert "orders (prod)" not in {g["name"] for g in (await listing(client, w))["groups"]}


async def test_sweep_requeues_a_settings_regroup_that_was_lost(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review B: the after-commit job is the fast path only. The hourly sweep also queues a
    regroup of every connection whose settings changed after its visible snapshot was last
    regrouped (a crash between the commit and the enqueue loses nothing)."""
    import cloudoptics.platform.jobs as platform_jobs

    w = await built(client, login, owner_sql, "serverless")
    owner_sql(
        "INSERT INTO map_setting (tenant_id, app_tag_keys, env_tag_keys) "
        "VALUES (%s, ARRAY['team'], ARRAY[]::text[])",
        w.tenant,
    )  # committed, and its regroup never queued
    queued: list[tuple[str, str]] = []

    async def fake_regroup(app: Any, tenant_id: str, connection_id: str) -> None:
        queued.append((tenant_id, connection_id))

    async def fake_build(*_: Any) -> None:
        return None

    monkeypatch.setattr(costmap_jobs, "defer_regroup", fake_regroup)
    monkeypatch.setattr(build, "defer_build", fake_build)
    monkeypatch.setattr(costmap_jobs, "defer_cost", fake_build)  # stage 3 re-costs (others')
    monkeypatch.setattr(platform_jobs, "get_job_app", lambda: None)
    await costmap_jobs.build_sweep(0)
    assert (w.tenant, w.connection) in queued
    # The queued job runs; the next sweep leaves the connection alone.
    assert await build.regroup_connection(uuid.UUID(w.tenant), uuid.UUID(w.connection))
    assert "orders (prod)" not in {g["name"] for g in (await listing(client, w))["groups"]}
    queued.clear()
    await costmap_jobs.build_sweep(0)
    assert (w.tenant, w.connection) not in queued


async def test_cross_tenant_group_is_404(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    body = {"version": web["version"]}
    own = f"/v1/tenants/{tenant_b}/map/applications/{web['id']}"
    assert (await client.get(own, headers=headers_b)).status_code == 404
    for action in ("confirm", "reject", "restore"):
        assert (
            await client.post(f"{own}/{action}", headers=headers_b, json=body)
        ).status_code == 404
    merge = {"version": 1, "others": [{"id": web["id"], "version": web["version"]}]}
    assert (await client.post(f"{own}/merge", headers=headers_b, json=merge)).status_code == 404
    assert (
        await client.patch(own, headers=headers_b, json={**body, "name": "x"})
    ).status_code == 404
    theirs = f"{w.base}/applications/{web['id']}"
    assert (await client.get(theirs, headers=headers_b)).status_code == 404
    create = {"connectionId": w.connection, "name": "X", "nodeIds": [messy("web-1")]}
    r = await client.post(
        f"/v1/tenants/{tenant_b}/map/applications", headers=headers_b, json=create
    )
    assert r.status_code == 404
    [(status, version)] = owner_sql(
        "SELECT status, version FROM map_group WHERE id = %s", web["id"]
    )
    assert (status, version) == ("suggested", web["version"])


async def test_unknown_patch_field_is_422(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    path = f"{w.base}/applications/{web['id']}"
    for field in ("status", "confirmedWithoutEdit", "edited", "signal", "shared", "rules"):
        body = {"version": web["version"], "name": "x", field: "confirmed"}
        assert (await client.patch(path, headers=w.headers, json=body)).status_code == 422, field
    body = {"version": web["version"], "extra": 1}
    assert (await act(client, w, web["id"], "confirm", body)).status_code == 422
    assert (
        await client.patch(path, headers=w.headers, json={"version": web["version"]})
    ).status_code == 422
    [(status, edited)] = owner_sql("SELECT status, edited FROM map_group WHERE id = %s", web["id"])
    assert (status, edited) == ("suggested", False)


@pytest.mark.usefixtures("gcp")
async def test_routes_not_reachable_with_invite_session(
    client: AsyncClient, login, owner_sql, request: pytest.FixtureRequest
) -> None:
    tenant, _, owner = await connected(client, login, owner_sql)
    box = request.getfixturevalue("outbox")
    to = admin_email()
    assert (await send(client, tenant, owner, to, "gcp")).status_code == 201
    link = link_token(box, to)
    session, _ = await opened(client, box, to)
    raw = session["Authorization"].split(" ", 1)[1]
    attempts = [session, {"Authorization": f"Bearer {raw}"}, {"Authorization": f"Bearer {link}"}]
    g = uuid.uuid4()
    base = f"/v1/tenants/{tenant}/map"
    calls = [
        ("GET", f"{base}/applications"),
        ("POST", f"{base}/applications"),
        ("GET", f"{base}/applications/{g}"),
        ("PATCH", f"{base}/applications/{g}"),
        ("POST", f"{base}/applications/{g}/confirm"),
        ("POST", f"{base}/applications/{g}/reject"),
        ("POST", f"{base}/applications/{g}/restore"),
        ("POST", f"{base}/applications/{g}/merge"),
        ("GET", f"{base}/settings"),
        ("PUT", f"{base}/settings"),
    ]
    for method, path in calls:
        for headers in attempts:
            r = await client.request(method, path, headers=headers, json={})
            assert r.status_code in (401, 403), f"{method} {path}: {r.status_code}"


async def test_writes_audit_rows(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    web, admin = group(entry, "web"), group(entry, "admin-alb")
    path = f"{w.base}/applications/{web['id']}"
    d = (
        await client.patch(
            path, headers=w.headers, json={"version": web["version"], "name": "Shop"}
        )
    ).json()
    d = (
        await act(
            client,
            w,
            web["id"],
            "merge",
            {"version": d["version"], "others": [{"id": admin["id"], "version": admin["version"]}]},
        )
    ).json()
    d = (await act(client, w, web["id"], "confirm", {"version": d["version"]})).json()
    d = (await act(client, w, web["id"], "restore", {"version": d["version"]})).json()
    batch = group(entry, "batch")
    await act(client, w, batch["id"], "reject", {"version": batch["version"]})
    picked = [d["addable"][0]["nodeId"]]
    await client.post(
        f"{w.base}/applications",
        headers=w.headers,
        json={"connectionId": w.connection, "name": "Mine", "nodeIds": picked},
    )
    await client.put(
        f"{w.base}/settings", headers=w.headers, json={"appTagKeys": ["app"], "envTagKeys": ["env"]}
    )
    rows = owner_sql(AUDITED, w.tenant)
    assert [r[0] for r in rows] == [
        "map.group_edited",
        "map.group_merged",
        "map.group_confirmed",
        "map.group_restored",
        "map.group_rejected",
        "map.group_created",
        "map.settings_changed",
    ]
    text = json.dumps([r[1] for r in rows])
    assert "arn:" not in text and ACCOUNT not in text  # ids, names and counts only
    assert rows[1][1]["others"] == [admin["id"]] and rows[0][1]["name"] == "Shop"


# --- exit gate (F2) --------------------------------------------------------------------------


async def test_writes_and_builds_wait_for_the_connection_lock(
    client: AsyncClient, login, owner_sql
) -> None:
    """S21: a route's decision and a build of the same connection never interleave. Both take
    the connection's advisory lock before any snapshot or group row lock, so a build of a newer
    snapshot reads the groups only once the decision has committed."""
    w = await built(client, login, owner_sql)
    web = group(await listing(client, w), "web")
    t, c = uuid.UUID(w.tenant), uuid.UUID(w.connection)
    async with get_sessionmaker()() as holder, holder.begin():
        await scope(holder, tenant_id=t)
        await build.lock_connection(holder, c)
        confirm = act(client, w, web["id"], "confirm", {"version": web["version"]})
        route = asyncio.create_task(confirm)
        rebuild = asyncio.create_task(build.derive_snapshot(t, w.snapshot))
        regroup = asyncio.create_task(build.regroup_connection(t, c))
        await asyncio.sleep(1.5)
        assert not route.done() and not rebuild.done() and not regroup.done()
    assert (await route).status_code == 200
    assert await rebuild == "skipped"
    assert await regroup is True


def test_exit_gate_counts_decided_suggestions_only() -> None:
    rows = [
        GateRow("component", "confirmed", True, None),
        GateRow("stack", "confirmed", True, None),
        GateRow("tag", "confirmed", False, None),  # edited, then confirmed
        GateRow("tag", "rejected", None, None),
        GateRow("component", "rejected", None, "g-1"),  # merged: counts as an edit
        GateRow("component", "suggested", None, None),  # undecided: left out
        GateRow("manual", "confirmed", None, None),  # never a suggestion
        GateRow("shared", "confirmed", None, None),  # infrastructure (A2)
    ]
    gate = exit_gate(rows)
    assert (gate.confirmed_without_edit, gate.decided) == (2, 5)
    assert gate.score == pytest.approx(0.4)
    assert exit_gate([GateRow("tag", "suggested", None, None)]).score is None


# --- captures for the web types ---------------------------------------------------------------

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)")


def stable(value: Any, ids: dict[str, str]) -> Any:
    """The same JSON on every run: ids numbered by first sight, timestamps fixed."""

    def one(m: re.Match[str]) -> str:
        return ids.setdefault(m.group(0), f"00000000-0000-4000-8000-{len(ids) + 1:012d}")

    raw = UUID.sub(one, json.dumps(value, indent=2, sort_keys=True))
    return json.loads(STAMP.sub("2026-12-16T09:00:00Z", raw))


async def test_response_captures_written(client: AsyncClient, login, owner_sql) -> None:
    w = await built(client, login, owner_sql)
    entry = await listing(client, w)
    web = group(entry, "web")
    d = (await act(client, w, web["id"], "confirm", {"version": web["version"]})).json()
    owner_sql(
        "INSERT INTO map_group_answer (group_id, tenant_id, live, downtime, sensitivity, "
        "busiest, busiest_tz) VALUES (%s, %s, 'live', 'hours', 'personal', 'business_hours', "
        "'Europe/London')",
        web["id"],
        w.tenant,
    )
    batch = group(entry, "batch")
    await act(client, w, batch["id"], "reject", {"version": batch["version"]})
    entries = (
        await client.get(f"{w.base}/applications?include=rejected", headers=w.headers)
    ).json()
    for e in entries:  # group ids are uuid7s made in the same instant: order by name instead
        e["groups"].sort(key=lambda g: (g["name"], g["signal"]))
    one = await detail(client, w, web["id"])
    # The detail lists its members, addable resources and edges in the database's text order
    # (MEMBERS, ADDABLE and EDGES in group_routes), and that follows the database's collation:
    # a glibc en_US.utf8 database (CI's PostgreSQL image) ignores the "_" and puts
    # vpce_interface before vpc_peering, a "C" database the other way round. The capture uses
    # the same keys in code point order, so it is the same file on every database.
    one["members"].sort(key=lambda m: (m["role"] != "member", m["kind"], m["nodeId"]))
    one["addable"].sort(key=lambda a: (a["kind"], a["nodeId"]))
    one["edges"].sort(key=lambda e: (e["src"], e["dst"], e["kind"]))
    ids: dict[str, str] = {}
    WEB_FIXTURES.mkdir(parents=True, exist_ok=True)
    for name, value in (
        ("costmap-applications.json", entries),
        ("costmap-application.json", one),
        (
            "costmap-settings.json",
            (await client.get(f"{w.base}/settings", headers=w.headers)).json(),
        ),
    ):
        path = WEB_FIXTURES / name
        path.write_text(
            json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        assert json.loads(path.read_text(encoding="utf-8"))
    assert d["status"] == "confirmed"
