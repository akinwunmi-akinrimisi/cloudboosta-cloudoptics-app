"""The application map's routes: enable, refresh and coverage (ADR-023 sections 9 and 11).

Roles (enable: admin; refresh: member; coverage: viewer), another workspace's connection (404),
a connect-invite session (refused), duplicate refreshes (one job), and what the "couldn't see"
lines may say (fixed wording, counts only: never AWS text, account ids or node attributes).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from test_connect_invites import admin_email, gcp, link_token, opened, outbox, send  # noqa: F401
from test_costmap_discovery import discover_name, world  # noqa: F401
from test_ingestion import connected
from test_mfa_policy import add_member

from cloudoptics.connectors import aws
from cloudoptics.costmap.jobs import settle
from cloudoptics.platform.settings import get_settings

JOBS = "SELECT count(*) FROM procrastinate_jobs WHERE args->>'connection_id' = %s"
FOREIGN_ACCOUNT = "999999999999"
AUDITED = "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action = %s"


async def as_role(client: AsyncClient, login, owner_sql, tenant: str, role: str) -> dict[str, str]:
    email = await add_member(client, login, owner_sql, tenant, role)
    return await login(email)


def enable_path(tenant: object, connection: object) -> str:
    return f"/v1/tenants/{tenant}/connections/{connection}/map/enable"


def refresh_path(tenant: object) -> str:
    return f"/v1/tenants/{tenant}/map/refresh"


def coverage_path(tenant: object) -> str:
    return f"/v1/tenants/{tenant}/map/coverage"


def add_snapshot(
    owner_sql, tenant: object, connection: object, coverage: dict[str, Any], status: str = "partial"
) -> str:  # type: ignore[no-untyped-def]
    snapshot = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, regions, coverage, "
        "node_count, collector_version, finished_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, 3, 's1.0', now())",
        snapshot,
        str(tenant),
        str(connection),
        status,
        ["eu-west-1", "us-east-1"],
        json.dumps(coverage),
    )
    for node_id, kind, attrs in (
        ("i-1", "ec2_instance", {"secret": "hunter2-attr"}),
        ("i-2", "ec2_instance", {}),
        ("vpc-1", "vpc", {}),
    ):
        owner_sql(
            "INSERT INTO map_node (tenant_id, snapshot_id, node_id, kind, native_id, account_id, "
            "attrs) VALUES (%s, %s, %s, %s, %s, '111122223333', %s)",
            str(tenant),
            snapshot,
            node_id,
            kind,
            node_id,
            json.dumps(attrs),
        )
    return snapshot


# --- enable ------------------------------------------------------------------------------


LINKS = (
    "SELECT after FROM audit_log WHERE tenant_id = %s AND action = 'connection.map_requested' "
    "ORDER BY id"
)


def on_stack(owner_sql, connection: str, stack: str) -> None:  # type: ignore[no-untyped-def]
    owner_sql("UPDATE cloud_connection SET stack_name = %s WHERE id = %s", stack, connection)


async def test_enable_returns_update_url_for_admin(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    on_stack(owner_sql, connection, aws.ACCESS_STACK_NAME)
    r = await client.post(enable_path(tenant, connection), headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"updateUrl", "link", "parameter", "value"}
    assert body["link"] == "stack_update"
    assert (body["parameter"], body["value"]) == ("EnableApplicationMap", "true")
    assert aws.ACCESS_TEMPLATE_VERSION == "2.4.0"  # 2.1.0 added the map role
    expected = aws.stack_update_url(get_settings().cfn_access_template_url, aws.ACCESS_STACK_NAME)
    assert body["updateUrl"] == expected
    assert "cloudoptics-access.yaml" in body["updateUrl"]
    assert f"stackId={aws.ACCESS_STACK_NAME}" in body["updateUrl"]
    # The callback changes map_access, not this request.
    assert owner_sql("SELECT map_access FROM cloud_connection WHERE id = %s", connection) == [
        ("off",)
    ]
    log = await client.get(f"/v1/tenants/{tenant}/audit-log", headers=headers)
    assert "connection.map_requested" in [e["action"] for e in log.json()["entries"]]
    # The row names the link the admin was given, never the link (it carries the external id).
    assert owner_sql(LINKS, tenant) == [
        ({"parameter": "EnableApplicationMap", "value": "true", "link": "stack_update"},)
    ]


async def test_enable_for_an_older_stack_opens_the_move_link(
    client: AsyncClient, login, quick_create, owner_sql
) -> None:
    from test_access_connect import link_params

    tenant, connection, headers = await connected(client, login, owner_sql)
    # The access stack: its own update page. An older billing-only stack cannot take the map
    # parameter, so it gets the move link: the access stack, created with the map on, for
    # this same connection.
    on_stack(owner_sql, connection, aws.ACCESS_STACK_NAME)
    same = (await client.post(enable_path(tenant, connection), headers=headers)).json()
    assert "stacks/update" in same["updateUrl"]
    for older in (aws.STACK_NAME, "cloudoptics-billing"):
        on_stack(owner_sql, connection, older)
        r = await client.post(enable_path(tenant, connection), headers=headers)
        assert r.status_code == 200, r.text
        url = r.json()["updateUrl"]
        assert r.json()["link"] == "move"
        assert "stacks/create/review" in url and "stacks/update" not in url
        params = link_params(url)
        assert params["param_EnableApplicationMap"] == "true"
        assert params["param_ConnectionRef"] == f"c:{connection}"
        assert params["param_TenantId"] == tenant
        assert params["param_ExternalId"] not in json.dumps(owner_sql(LINKS, tenant))
    assert [after["link"] for (after,) in owner_sql(LINKS, tenant)] == [
        "stack_update",
        "move",
        "move",
    ]


async def test_enable_for_an_older_stack_without_quick_create_sends_to_the_move_steps(
    client: AsyncClient, login, owner_sql
) -> None:
    """Quick-create off (the default): no link can create the access stack with the map on,
    and updating the older stack in place with the access template is not the move. So the
    admin is told to move first, and nothing is audited because no link was given."""
    assert get_settings().cfn_quick_create_enabled is False
    tenant, connection, headers = await connected(client, login, owner_sql)
    for older in (aws.STACK_NAME, "cloudoptics-billing"):
        on_stack(owner_sql, connection, older)
        r = await client.post(enable_path(tenant, connection), headers=headers)
        assert r.status_code == 409, r.text
        body = r.json()
        assert "Move to the single stack" in body["title"]
        assert "updateUrl" not in body
    assert owner_sql(AUDITED, tenant, "connection.map_requested") == [(0,)]
    assert owner_sql("SELECT map_access FROM cloud_connection WHERE id = %s", connection) == [
        ("off",)
    ]
    # The access stack still gets its in-place update page with quick-create off.
    on_stack(owner_sql, connection, aws.ACCESS_STACK_NAME)
    r = await client.post(enable_path(tenant, connection), headers=headers)
    assert r.status_code == 200, r.text
    assert "stacks/update" in r.json()["updateUrl"]


async def test_enable_forbidden_for_member(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, _ = await connected(client, login, owner_sql)
    for role in ("member", "viewer"):
        who = await as_role(client, login, owner_sql, tenant, role)
        r = await client.post(enable_path(tenant, connection), headers=who)
        assert r.status_code == 403, role
    assert owner_sql(AUDITED, tenant, "connection.map_requested") == [(0,)]


async def test_enable_404_for_gcp_connection(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET provider = 'gcp' WHERE id = %s", connection)
    r = await client.post(enable_path(tenant, connection), headers=headers)
    assert r.status_code == 404
    assert (
        await client.post(enable_path(tenant, uuid.uuid4()), headers=headers)
    ).status_code == 404


async def test_enable_other_workspaces_connection_is_404(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant_a, connection_a, headers_a = await connected(client, login, owner_sql)
    on_stack(owner_sql, connection_a, aws.ACCESS_STACK_NAME)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    # B's admin names A's connection under B's own path: 404, not 403.
    assert (
        await client.post(enable_path(tenant_b, connection_a), headers=headers_b)
    ).status_code == 404
    # A's admin names B's workspace in the path: the same 404 as a workspace that is not there.
    assert (
        await client.post(enable_path(tenant_b, connection_a), headers=headers_a)
    ).status_code == 404
    assert (
        await client.post(enable_path(tenant_a, connection_a), headers=headers_a)
    ).status_code == 200


# --- refresh -----------------------------------------------------------------------------


async def two_connections(client: AsyncClient, login, owner_sql) -> tuple[Any, ...]:  # type: ignore[no-untyped-def]
    """One AWS connection with the map on, and a second one with it off."""
    tenant, on, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", on)
    owner_sql(
        "INSERT INTO cloud_account (id, tenant_id, connection_id, provider_account_id, "
        "account_type) SELECT gen_random_uuid(), tenant_id, id, provider_account_id, "
        "'standalone' FROM cloud_connection WHERE id = %s",
        on,
    )
    r = await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": "444455556666"}, headers=headers
    )
    assert r.status_code == 201, r.text
    off = r.json()["connection"]["id"]
    owner_sql("UPDATE cloud_connection SET status = 'healthy' WHERE id = %s", off)
    return tenant, on, off, headers


@pytest.mark.usefixtures("discover_name")
async def test_refresh_defers_for_map_on_connections(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    tenant, on, off, headers = await two_connections(client, login, owner_sql)
    r = await client.post(refresh_path(tenant), headers=headers)
    await settle()
    assert r.status_code == 200, r.text
    assert r.json() == {"queued": 1}
    assert owner_sql(JOBS, str(on)) == [(1,)]
    assert owner_sql(JOBS, off) == [(0,)]
    log = await client.get(f"/v1/tenants/{tenant}/audit-log", headers=headers)
    [entry] = [e for e in log.json()["entries"] if e["action"] == "map.refresh_requested"]
    assert entry["after"] == {"connections": 1}
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", str(on))


@pytest.mark.usefixtures("discover_name")
async def test_duplicate_refresh_queues_one_job(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    tenant, on, _, headers = await two_connections(client, login, owner_sql)
    for _ in range(3):
        r = await client.post(refresh_path(tenant), headers=headers)
        assert r.status_code == 200 and r.json() == {"queued": 1}  # already queued is not an error
    await settle()
    assert owner_sql(JOBS, str(on)) == [(1,)]
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", str(on))


@pytest.mark.usefixtures("world")
async def test_refresh_discovers_inline_after_the_request_commits(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "jobs_mode", "inline")
    tenant, on, _, headers = await two_connections(client, login, owner_sql)
    assert (await client.post(refresh_path(tenant), headers=headers)).json() == {"queued": 1}
    await settle()
    rows = owner_sql("SELECT status FROM map_snapshot WHERE connection_id = %s", str(on))
    assert rows == [("succeeded",)]
    assert owner_sql(JOBS, str(on)) == [(0,)]


@pytest.mark.usefixtures("discover_name")
async def test_refresh_roles_and_other_workspaces(
    client: AsyncClient, login, owner_sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    tenant, on, *_ = await two_connections(client, login, owner_sql)
    viewer = await as_role(client, login, owner_sql, str(tenant), "viewer")
    assert (await client.post(refresh_path(tenant), headers=viewer)).status_code == 403
    member = await as_role(client, login, owner_sql, str(tenant), "member")
    assert (await client.post(refresh_path(tenant), headers=member)).json() == {"queued": 1}
    await settle()
    # Another workspace's admin queues nothing for this one, and cannot use this path.
    other, _, other_headers = await connected(client, login, owner_sql)
    assert (await client.post(refresh_path(other), headers=other_headers)).json() == {"queued": 0}
    assert (await client.post(refresh_path(tenant), headers=other_headers)).status_code == 404
    await settle()
    assert owner_sql(JOBS, str(on)) == [(1,)]
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", str(on))


# --- coverage ----------------------------------------------------------------------------

HOSTILE = "arn:aws:iam::999999999999:role/Leak AccessDenied: User is not authorized"
COVERAGE = {
    "accounts": {"111122223333": "ok", FOREIGN_ACCOUNT: "no_map_role", "222233334444": "error"},
    "calls": {
        "ec2:DescribeInstances": {"us-east-1": "ok", "eu-west-1": "denied"},
        "ec2:DescribeVolumes": {"us-east-1": "denied"},
        "rds:DescribeDBInstances": {"us-east-1": "throttled"},
        "dynamodb:ListTables": {"us-east-1": "not_called"},
        "resource-explorer-2:ListResources": {"global": "not_available"},
        "s3:ListBuckets": {"global": "ok"},
    },
    "uncovered": {
        "states:stateMachine": 3,
        "s3:bucket (other Regions)": 2,
        HOSTILE: 4,
    },
}


async def covered(client: AsyncClient, login, owner_sql) -> tuple[str, str, dict[str, str], str]:
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", connection)
    snapshot = add_snapshot(owner_sql, tenant, connection, COVERAGE)
    return tenant, connection, headers, snapshot


async def test_coverage_lists_couldnt_see_lines(client: AsyncClient, login, owner_sql) -> None:
    tenant, connection, headers, snapshot = await covered(client, login, owner_sql)
    r = await client.get(coverage_path(tenant), headers=headers)
    assert r.status_code == 200, r.text
    [entry] = r.json()
    assert entry["connectionId"] == connection
    assert entry["mapAccess"] == "on"
    latest = entry["latest"]
    assert latest["snapshotId"] == snapshot
    assert (latest["status"], latest["nodeCount"]) == ("partial", 3)
    assert latest["regions"] == ["eu-west-1", "us-east-1"]
    assert latest["countsByKind"] == {"ec2_instance": 2, "vpc": 1}
    lines = {line["item"]: line["detail"] for line in latest["couldntSee"]}
    assert set(latest["couldntSee"][0]) == {"key", "item", "detail", "costUsd", "costShown", "link"}
    assert latest["couldntSee"][0]["key"] == "denied"
    # Denied calls grouped by service; throttled and not-called ones are "couldn't check".
    assert "EC2 (denied)" in lines and "Turn on" not in lines["EC2 (denied)"]
    assert "denied them" in lines["EC2 (denied)"] and "organisation policy" in lines["EC2 (denied)"]
    assert "StackSet" in lines["Accounts without the map role"]
    assert "rds" in " ".join(lines).lower() and "dynamodb" in " ".join(lines).lower()
    assert len([i for i in lines if i.startswith("EC2")]) == 1  # two denied actions, one line
    assert "S3" not in " ".join(i for i in lines if "denied" in i)  # ok calls say nothing
    assert lines["Accounts without the map role"].startswith("1 account")
    assert lines["Accounts we couldn't reach"].startswith("1 account")
    assert lines["Step Functions state machines"] == (
        "3 Step Functions state machines we don't draw yet"
    )
    assert "S3 buckets in other Regions" in lines
    assert lines["Lambda VPC placement"].startswith("Not read, because these settings can hold")
    assert "CloudFront origins and API Gateway integrations" in lines
    assert "SNS subscribers" in lines and "Not offered" in lines["SNS subscribers"]
    assert "VPC Flow Logs" in lines["Actual traffic between resources"]
    assert "Resource Explorer" in lines["Resources we don't draw"]


async def test_coverage_leaks_nothing_from_aws_or_nodes(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, _, headers, _ = await covered(client, login, owner_sql)
    r = await client.get(coverage_path(tenant), headers=headers)
    assert r.status_code == 200 and r.json()[0]["latest"]["couldntSee"]
    text = r.text
    for leaked in (FOREIGN_ACCOUNT, "111122223333", "222233334444", "Leak", "AccessDenied",
                   "hunter2", "arn:", "i-1", "attrs"):  # fmt: skip
        assert leaked not in text, leaked


async def test_failed_last_run_is_shown_beside_the_older_good_map(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, headers, good = await covered(client, login, owner_sql)
    owner_sql("UPDATE map_snapshot SET started_at = now() - interval '2 days' WHERE id = %s", good)
    failed = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, coverage, "
        "collector_version, finished_at) VALUES (%s, %s, %s, 'failed', %s, 's1.0', now())",
        failed,
        tenant,
        connection,
        json.dumps({"note": "AccessDenied: arn:aws:iam::999999999999:role/Leak"}),
    )
    r = await client.get(coverage_path(tenant), headers=headers)
    [entry] = r.json()
    assert entry["latest"]["snapshotId"] == good  # the map shown is still the good one
    assert entry["lastRun"]["status"] == "failed"
    assert set(entry["lastRun"]) == {"status", "startedAt", "finishedAt"}
    details = [line["detail"] for line in entry["latest"]["couldntSee"]]
    assert details.count("The last check failed, so this shows the previous result.") == 1
    for leaked in ("AccessDenied", "arn:", FOREIGN_ACCOUNT, "Leak"):
        assert leaked not in r.text
    # With a newer good run there is no such line.
    owner_sql(
        "UPDATE map_snapshot SET started_at = now() - interval '3 days' WHERE id = %s", failed
    )
    [entry] = (await client.get(coverage_path(tenant), headers=headers)).json()
    assert entry["lastRun"]["status"] == "partial"
    assert "The last check failed" not in " ".join(
        line["detail"] for line in entry["latest"]["couldntSee"]
    )


async def test_coverage_without_a_snapshot_and_for_other_connections(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    [entry] = (await client.get(coverage_path(tenant), headers=headers)).json()
    assert entry == {
        "connectionId": connection,
        "mapAccess": "off",
        "mapCheckedAt": None,
        "latest": None,
        "lastRun": None,
    }
    owner_sql("UPDATE cloud_connection SET provider = 'gcp' WHERE id = %s", connection)
    assert (await client.get(coverage_path(tenant), headers=headers)).json() == []


async def test_coverage_leaves_out_disconnected_connections(
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, connection, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET status = 'disconnected' WHERE id = %s", connection)
    assert (await client.get(coverage_path(tenant), headers=headers)).json() == []


async def test_coverage_viewer_allowed(client: AsyncClient, login, owner_sql) -> None:
    tenant, _, _, _ = await covered(client, login, owner_sql)
    viewer = await as_role(client, login, owner_sql, tenant, "viewer")
    r = await client.get(coverage_path(tenant), headers=viewer)
    assert r.status_code == 200 and r.json()[0]["latest"]["couldntSee"]


async def test_coverage_is_per_workspace(client: AsyncClient, login, owner_sql) -> None:
    tenant_a, connection_a, *_ = await covered(client, login, owner_sql)
    tenant_b, connection_b, headers_b = await connected(client, login, owner_sql)
    seen = (await client.get(coverage_path(tenant_b), headers=headers_b)).json()
    assert [e["connectionId"] for e in seen] == [connection_b]
    assert seen[0]["latest"] is None
    assert (await client.get(coverage_path(tenant_a), headers=headers_b)).status_code == 404
    assert connection_a not in (await client.get(coverage_path(tenant_b), headers=headers_b)).text


# --- invite sessions ---------------------------------------------------------------------


@pytest.mark.usefixtures("gcp")
async def test_routes_not_reachable_with_invite_session(
    client: AsyncClient, login, owner_sql, request: pytest.FixtureRequest
) -> None:
    tenant, connection, owner = await connected(client, login, owner_sql)
    box = request.getfixturevalue("outbox")
    to = admin_email()
    assert (await send(client, tenant, owner, to, "gcp")).status_code == 201
    link = link_token(box, to)
    session, _ = await opened(client, box, to)
    raw = session["Authorization"].split(" ", 1)[1]
    attempts = [session, {"Authorization": f"Bearer {raw}"}, {"Authorization": f"Bearer {link}"}]
    calls = [
        ("POST", enable_path(tenant, connection)),
        ("POST", refresh_path(tenant)),
        ("GET", coverage_path(tenant)),
    ]
    for method, path in calls:
        for headers in attempts:
            r = await client.request(method, path, headers=headers)
            assert r.status_code in (401, 403), f"{method} {path}: {r.status_code}"
    for action in ("connection.map_requested", "map.refresh_requested"):
        assert owner_sql(AUDITED, tenant, action) == [(0,)]
