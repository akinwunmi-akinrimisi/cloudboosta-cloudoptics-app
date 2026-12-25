"""The application map's access flag: the stack's callback, the role check, the quick-create link.

``cloud_connection.map_access`` is off, requested, on or lost (ADR-023 section 8). The map role
is optional, so its check never changes a connection's status or health (S4).
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
import pytest
from botocore.exceptions import ConnectTimeoutError
from fake_aws import FakeClient, FakeSession, FakeSessionFactory, client_error, healthy_clients
from httpx import AsyncClient
from test_access_connect import account, callback_body, link_params, new_link
from test_connections import workspace

from cloudoptics.connectors import aws
from cloudoptics.costmap.access import check_map_access

DENIED = client_error("AccessDenied", "AssumeRole")
FIX = "Update the Cloudoptics stack and set EnableApplicationMap to true."


class MapFactory(FakeSessionFactory):
    """Assumes the billing role as usual and the map role as ``map_error`` allows."""

    def __init__(self, acct: str, map_error: Exception | None = None, billing_error=None) -> None:
        clients = healthy_clients(acct) | {"ec2": FakeClient(describe_vpcs={"Vpcs": []})}
        super().__init__(clients)
        self.map_error = map_error
        self.billing_error = billing_error

    def assume(self, role_arn: str, external_id: str, name: str) -> FakeSession:
        self.calls.append((role_arn, external_id, name))
        is_map = role_arn.endswith(f"/{aws.MAP_ROLE_NAME}")
        error = self.map_error if is_map else self.billing_error
        if error is not None:
            raise error
        return FakeSession(self.clients)

    def map_calls(self) -> list[tuple[str, str, str]]:
        return [c for c in self.calls if c[0].endswith(f"/{aws.MAP_ROLE_NAME}")]


@pytest.fixture
async def factory():  # type: ignore[no-untyped-def]
    from cloudoptics.connectors import service
    from cloudoptics.costmap.jobs import settle

    def make(acct: str, **kw: Any) -> MapFactory:
        made = MapFactory(acct, **kw)
        service.set_session_factory(made)
        return made

    yield make
    await settle()  # inline discoveries the map turning on started, while the fakes are set
    service.set_session_factory(None)


async def connect(
    client: AsyncClient, login, acct: str, **extra: Any
) -> tuple[str, dict[str, str], dict[str, str], str]:
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct, **extra))
    assert r.status_code == 200, r.text
    return tenant, headers, params, r.json()["connectionId"]


def stored(owner_sql, connection_id: str) -> tuple[str, Any, str]:  # type: ignore[no-untyped-def]
    [row] = owner_sql(
        "SELECT map_access, map_checked_at, status FROM cloud_connection WHERE id = %s",
        connection_id,
    )
    return row


async def actions(client: AsyncClient, tenant: str, headers: dict[str, str]) -> list[str]:
    log = await client.get(f"/v1/tenants/{tenant}/audit-log", headers=headers)
    return [e["action"] for e in log.json()["entries"]]


async def checks(
    client: AsyncClient, tenant: str, headers: dict[str, str], connection_id: str
) -> dict[str, Any]:
    r = await client.get(f"/v1/tenants/{tenant}/connections/{connection_id}", headers=headers)
    return {c["id"]: c for c in r.json()["permissionChecks"]}


# The callback --------------------------------------------------------------------------


async def test_callback_with_map_flag_requests_map(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    factory(acct, map_error=DENIED)  # the role is not reachable yet, so it stays requested
    tenant, headers, _, conn = await connect(client, login, acct, mapEnabled=True)
    access, checked_at, _ = stored(owner_sql, conn)
    assert access == "requested"
    assert checked_at is not None
    assert "connection.map_requested" in await actions(client, tenant, headers)
    shown = (await client.get(f"/v1/tenants/{tenant}/connections", headers=headers)).json()
    assert shown[0]["mapAccess"] == "requested"


async def test_callback_false_turns_map_off_and_audits(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    factory(acct)
    tenant, headers, params, conn = await connect(client, login, acct, mapEnabled=True)
    assert stored(owner_sql, conn)[0] == "on"
    r = await client.post(
        "/v1/cfn/callback",
        json=callback_body(params, acct, requestType="Update", mapEnabled=False),
    )
    assert r.status_code == 200, r.text
    assert stored(owner_sql, conn)[0] == "off"
    assert "connection.map_turned_off" in await actions(client, tenant, headers)


async def test_callback_without_map_flag_leaves_map_access(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    factory(acct)
    tenant, headers, params, conn = await connect(client, login, acct, mapEnabled=True)
    for state in ("on", "lost", "requested", "off"):
        owner_sql("UPDATE cloud_connection SET map_access = %s WHERE id = %s", state, conn)
        r = await client.post(
            "/v1/cfn/callback", json=callback_body(params, acct, requestType="Update")
        )
        assert r.status_code == 200, r.text
        # Validation after the callback re-checks requested and lost (a working role moves them
        # to on); it never turns the map off or on by itself.
        assert stored(owner_sql, conn)[0] == ("on" if state in ("requested", "lost") else state)
    assert "connection.map_turned_off" not in await actions(client, tenant, headers)


async def test_callback_map_role_arn_is_not_trusted(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    made = factory(acct)
    evil = "arn:aws:iam::999999999999:role/SomethingElse"
    _, _, _, conn = await connect(client, login, acct, mapEnabled=True, mapRoleArn=evil)
    assert stored(owner_sql, conn)[0] == "on"
    assert {c[0] for c in made.map_calls()} == {aws.map_role_arn(acct)}
    assert all(c[0] != evil for c in made.calls)


# Validation ----------------------------------------------------------------------------


async def test_validation_turns_map_on_when_describe_vpcs_works(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    from cloudoptics.costmap.jobs import settle

    acct = account()
    made = factory(acct)
    tenant, headers, params, conn = await connect(client, login, acct, mapEnabled=True)
    access, checked_at, status = stored(owner_sql, conn)
    assert (access, status) == ("on", "healthy")
    assert checked_at is not None
    assert (await checks(client, tenant, headers, conn))["map_role"]["status"] == "ok"
    assert "connection.map_turned_on" in await actions(client, tenant, headers)
    [(_, external_id, name), *_] = made.map_calls()  # then the discovery's own assume
    assert name == aws.session_name(uuid.UUID(tenant), "map")
    assert external_id == params["param_ExternalId"]
    await settle()
    # Inline jobs: the discovery ran after the commit; nothing waits in a queue.
    jobs = "SELECT count(*) FROM procrastinate_jobs WHERE args->>'connection_id' = %s"
    assert owner_sql(jobs, conn) == [(0,)]


async def test_queue_mode_validation_queues_discovery_after_commit(
    client: AsyncClient, login, quick_create, factory, owner_sql, monkeypatch
) -> None:
    from cloudoptics.connectors import jobs as connector_jobs
    from cloudoptics.costmap import jobs as costmap_jobs
    from cloudoptics.platform.jobs import get_job_app
    from cloudoptics.platform.settings import get_settings

    acct = account()
    made = factory(acct, map_error=DENIED)
    tenant, _, _, conn = await connect(client, login, acct, mapEnabled=True)
    assert stored(owner_sql, conn)[0] == "requested"
    # The worker's validation (queue mode) now finds the role.
    made.map_error = None
    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    # The name the cached job app registered (a rebuilt app namespaces tasks again).
    [name] = [n for n in get_job_app().tasks if n.endswith(costmap_jobs.DISCOVER_TASK)]
    monkeypatch.setattr(costmap_jobs, "DISCOVER_TASK", name)
    await connector_jobs._validate(tenant, conn)
    await costmap_jobs.settle()
    assert stored(owner_sql, conn)[0] == "on"
    rows = owner_sql(
        "SELECT queue_name FROM procrastinate_jobs WHERE task_name = %s "
        "AND args->>'connection_id' = %s",
        name,
        conn,
    )
    assert rows == [("costmap",)]
    owner_sql("DELETE FROM procrastinate_jobs WHERE args->>'connection_id' = %s", conn)


async def test_validation_keeps_requested_when_role_missing(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    factory(acct, map_error=DENIED)
    tenant, headers, _, conn = await connect(client, login, acct, mapEnabled=True)
    access, _, status = stored(owner_sql, conn)
    assert (access, status) == ("requested", "healthy")
    check = (await checks(client, tenant, headers, conn))["map_role"]
    assert check["status"] == "error"
    assert check["label"] == "Read your architecture"
    assert check["hint"] == FIX
    assert "connection.map_turned_on" not in await actions(client, tenant, headers)


async def test_validation_marks_lost_and_keeps_billing_health(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    made = factory(acct)
    tenant, headers, _, conn = await connect(client, login, acct, mapEnabled=True)
    assert stored(owner_sql, conn)[0] == "on"
    made.map_error = DENIED
    r = await client.post(f"/v1/tenants/{tenant}/connections/{conn}/validate", headers=headers)
    assert r.status_code in (200, 202), r.text
    access, _, status = stored(owner_sql, conn)
    assert (access, status) == ("lost", "healthy")
    shown = (await client.get(f"/v1/tenants/{tenant}/connections/{conn}", headers=headers)).json()
    assert shown["status"] == "healthy" and shown["mapAccess"] == "lost"
    assert "connection.map_lost" in await actions(client, tenant, headers)


async def test_a_lost_map_is_rechecked_and_comes_back_on(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    made = factory(acct)
    tenant, headers, _, conn = await connect(client, login, acct, mapEnabled=True)
    made.map_error = DENIED
    path = f"/v1/tenants/{tenant}/connections/{conn}/validate"
    await client.post(path, headers=headers)
    assert stored(owner_sql, conn)[0] == "lost"
    await client.post(path, headers=headers)  # still denied: stays lost
    assert stored(owner_sql, conn)[0] == "lost"
    made.map_error = None  # the customer put the role back
    await client.post(path, headers=headers)
    assert stored(owner_sql, conn)[0] == "on"
    log = await actions(client, tenant, headers)
    assert log.count("connection.map_turned_on") == 2


async def test_a_new_map_request_delays_the_validation(
    client: AsyncClient, login, quick_create, factory, monkeypatch, owner_sql
) -> None:
    """Each callback compared here differs from the one before it only in ``mapEnabled``, on
    the same connection, with no stack change pending: the delay can only come from the map
    request (I3), not from a fresh connection or from changed stack values."""
    from cloudoptics.connectors import access

    seen: list[int] = []
    real = access.start_validation

    async def spy(*args: Any, **kwargs: Any) -> bool:
        seen.append(kwargs.get("delay_seconds", 0))
        return await real(*args, **kwargs)

    monkeypatch.setattr(access, "start_validation", spy)
    acct = account()
    factory(acct, map_error=DENIED)  # the role is not reachable yet, so the map stays requested
    _, _, params, conn = await connect(client, login, acct)  # no map flag
    assert seen == [0]  # a fresh connection on its own is not delayed

    def pending() -> Any:
        [(row,)] = owner_sql("SELECT pending_stack FROM cloud_connection WHERE id = %s", conn)
        return row

    update = callback_body(params, acct, requestType="Update")
    await client.post("/v1/cfn/callback", json=update)
    assert seen[-1] == 0  # the same stack again, map not asked for: at once
    assert pending() is None
    await client.post("/v1/cfn/callback", json={**update, "mapEnabled": True})
    assert seen[-1] == access.NEW_ROLE_DELAY_SECONDS  # only the map flag changed
    assert pending() is None  # so the delay is not the changed-stack delay
    assert stored(owner_sql, conn)[0] == "requested"
    await client.post("/v1/cfn/callback", json={**update, "mapEnabled": True})
    assert seen[-1] == 0  # already requested: not a new request, no delay
    assert len(seen) == 4


async def test_validation_transient_error_leaves_map_access(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    made = factory(acct)
    tenant, headers, _, conn = await connect(client, login, acct, mapEnabled=True)
    owner_sql("UPDATE cloud_connection SET map_checked_at = NULL WHERE id = %s", conn)
    made.map_error = client_error("Throttling", "AssumeRole")
    r = await client.post(f"/v1/tenants/{tenant}/connections/{conn}/validate", headers=headers)
    assert r.status_code in (200, 202), r.text
    access, checked_at, status = stored(owner_sql, conn)
    assert (access, status) == ("on", "healthy")
    assert checked_at is not None
    check = (await checks(client, tenant, headers, conn))["map_role"]
    assert check["status"] == "warning"  # "couldn't check", never "missing"
    assert "connection.map_lost" not in await actions(client, tenant, headers)


async def test_map_role_is_not_assumed_when_billing_failed_or_map_is_off(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    acct = account()
    made = factory(acct)
    tenant, headers, _, conn = await connect(client, login, acct)  # no map flag: off
    assert made.map_calls() == []
    owner_sql("UPDATE cloud_connection SET map_access = 'requested' WHERE id = %s", conn)
    made.billing_error = DENIED
    await client.post(f"/v1/tenants/{tenant}/connections/{conn}/validate", headers=headers)
    assert made.map_calls() == []
    assert stored(owner_sql, conn)[0] == "requested"


async def test_map_state_is_untouched_when_billing_turned_failed(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    """An account reserved by another workspace (0017) fails validation as AccountInUse."""
    acct = account()
    factory(acct)
    await connect(client, login, acct)  # the first workspace verifies and reserves it
    tenant, _, _, conn = await connect(client, login, acct, mapEnabled=True)
    access, checked_at, status = stored(owner_sql, conn)
    assert (access, status) == ("requested", "failed")
    assert checked_at is None
    assert owner_sql(
        "SELECT count(*) FROM procrastinate_jobs WHERE args->>'connection_id' = %s", conn
    ) == [(0,)]
    assert owner_sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = %s "
        "AND action = 'connection.map_turned_on'",
        tenant,
    ) == [(0,)]


async def test_a_stale_map_write_is_dropped(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    from cloudoptics.connectors.validation import Check
    from cloudoptics.costmap.access import apply_map_check
    from cloudoptics.platform.db import get_sessionmaker, scope

    acct = account()
    factory(acct, map_error=DENIED)
    tenant, _, _, conn = await connect(client, login, acct, mapEnabled=True)
    assert stored(owner_sql, conn)[0] == "requested"
    # The validation read "requested"; meanwhile a callback turned the map off.
    owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", conn)
    ok = Check("map_role", "Read your architecture", "ok", "Architecture readable.")
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        assert await apply_map_check(session, uuid.UUID(conn), ok, "requested") == "off"
    assert stored(owner_sql, conn)[0] == "off"
    jobs = "SELECT count(*) FROM procrastinate_jobs WHERE args->>'connection_id' = %s"
    assert owner_sql(jobs, conn) == [(0,)]
    audit = "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action = %s"
    assert owner_sql(audit, tenant, "connection.map_turned_on") == [(0,)]

    # Same for a lost verdict computed from an "on" that has since been turned off and on.
    owner_sql("UPDATE cloud_connection SET map_access = 'requested' WHERE id = %s", conn)
    bad = Check("map_role", "Read your architecture", "error", "No.", "Fix.")
    async with get_sessionmaker()() as session, session.begin():
        await scope(session, tenant_id=uuid.UUID(tenant))
        assert await apply_map_check(session, uuid.UUID(conn), bad, "on") == "requested"
    assert stored(owner_sql, conn)[0] == "requested"
    assert owner_sql(audit, tenant, "connection.map_lost") == [(0,)]


async def test_a_snapshot_cannot_point_at_another_workspaces_connection(
    client: AsyncClient, login, quick_create, factory, owner_sql
) -> None:
    factory(account())
    a, _, _, conn_a = await connect(client, login, account())
    _, _, _, conn_b = await connect(client, login, account())
    insert = (
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version) "
        "VALUES (%s, %s, %s, 'running', 'test')"
    )
    owner_sql(insert, uuid.uuid4(), a, conn_a)  # its own connection is fine
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        owner_sql(insert, uuid.uuid4(), a, conn_b)


# The check itself ----------------------------------------------------------------------


def _open(error: Exception | None = None, vpcs: Any = None):  # type: ignore[no-untyped-def]
    def open_session() -> FakeSession:
        if error is not None:
            raise error
        return FakeSession({"ec2": FakeClient(describe_vpcs=vpcs or {"Vpcs": []})})

    return open_session


@pytest.mark.parametrize(
    "code",
    [
        "AccessDenied",
        "AccessDeniedException",
        "UnauthorizedOperation",
        "NoSuchEntity",
        "NoSuchEntityException",
    ],
)
def test_definite_denials_are_errors(code: str) -> None:
    check = check_map_access(_open(client_error(code, "AssumeRole")))
    assert (check.id, check.label, check.status) == ("map_role", "Read your architecture", "error")
    assert check.hint == FIX


@pytest.mark.parametrize(
    "error",
    [
        client_error("InvalidClientTokenId"),  # our own credentials, not the customer's role
        # The broker's renewal refused: AWS's AccessDenied, about us (#221 review).
        aws.BrokerRenewalError(client_error("AccessDenied").response, "AssumeRole"),
        client_error("ExpiredToken"),
        client_error("Throttling"),
        client_error("InternalError"),
        client_error("ServiceUnavailable"),
        ConnectTimeoutError(endpoint_url="https://sts.amazonaws.com"),
    ],
)
def test_transient_failures_are_warnings(error: Exception) -> None:
    assert check_map_access(_open(error)).status == "warning"


def test_describe_vpcs_denial_after_assume_is_an_error() -> None:
    def open_session() -> FakeSession:
        return FakeSession({"ec2": FakeClient(describe_vpcs=client_error("UnauthorizedOperation"))})

    assert check_map_access(open_session).status == "error"


def test_working_role_is_ok() -> None:
    assert check_map_access(_open()).status == "ok"


# Names and links -----------------------------------------------------------------------


def test_map_role_arn() -> None:
    assert aws.map_role_arn("123456789012") == (
        "arn:aws:iam::123456789012:role/CloudopticsMapReader"
    )


def test_quick_create_url_carries_map_param() -> None:
    args: dict[str, Any] = {
        "external_id": "x" * 32,
        "principal_arn": "arn:aws:iam::111111111111:role/broker",
        "resource_template_url": "https://example.test/r.yaml",
        "callback_url": "https://example.test/cb",
        "connection_ref": f"i:{uuid.uuid4()}",
        "tenant_id": uuid.uuid4(),
    }
    off = aws.access_quick_create_url("https://example.test/a.yaml", **args)
    on = aws.access_quick_create_url("https://example.test/a.yaml", enable_map=True, **args)
    assert "param_EnableApplicationMap" not in off
    assert "param_EnableApplicationMap=true" in on
