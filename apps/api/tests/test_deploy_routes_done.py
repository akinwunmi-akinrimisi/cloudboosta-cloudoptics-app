""" "Mark as done" and the team day rate (plan Task 20, ADR-024 §10, X11, AC8).

- ``POST /v1/tenants/{t}/map/applications/{g}/moves/{move}/done`` (member, admin) records only:
  no AWS client is made and no AWS call is sent. The move and the workload must be in the
  application's latest ready report (404 otherwise). Audited ``costmap.move_done``.
- The day rate is on ``PATCH /v1/tenants/{t}`` (admin, audited): ``engineerDayCost`` and
  ``engineerDayCurrency`` together, or ``null`` for both. No default.
- The report converts it to USD at the report day's rate (``fx.quote``) and records both.

The captures ``apps/web/src/api/__fixtures__/deploy.done.json`` and ``tenant.dayrate.json`` are
written here from the real request and response.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import boto3
import botocore.client
import pytest
from httpx import AsyncClient
from test_costmap_group_routes import WEB_FIXTURES, stable
from test_costmap_routes import as_role
from test_deploy_report_job import fixed_asg_read, profiled, report
from test_ingestion import connected
from test_profile_job import DAY1, clear, cw, deploy_on

from cloudoptics.costmap import build, deploy_jobs, deploy_routes
from cloudoptics.costmap.deploy_jobs import DayRate, work_out
from cloudoptics.costmap.moves.catalogue import load_moves
from cloudoptics.costmap.options.catalogue import load_catalogue
from cloudoptics.platform.db import get_sessionmaker, scope
from cloudoptics.platform.settings import get_settings

__all__ = ["cw"]  # the CloudWatch fixture, used by name

NOT_AVAILABLE = {"detail": "Not available for this workspace."}
WORKLOAD = "w-0123456789abcdef"
OTHER_WORKLOAD = "w-fedcba9876543210"
MOVE = "T1"


def stub_aws(monkeypatch: Any) -> list[str]:
    """From now on, every boto3 client made and every AWS request sent (AC8); a request fails."""
    seen: list[str] = []
    real_client = boto3.session.Session.client

    def client(self: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(f"client:{args[0] if args else kwargs.get('service_name')}")
        return real_client(self, *args, **kwargs)

    def call(self: Any, operation: str, params: Any) -> Any:
        seen.append(f"call:{operation}")
        raise AssertionError("this must make no AWS call (AC8)")

    monkeypatch.setattr(boto3.session.Session, "client", client)
    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", call)
    return seen


@pytest.fixture
def aws_calls(monkeypatch: Any) -> Iterator[list[str]]:
    """Every boto3 client made and every AWS request sent during the test (AC8)."""
    yield stub_aws(monkeypatch)


async def ready_app(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> tuple[str, str, dict[str, str], str]:
    """A workspace with deployment advice on and one confirmed application whose latest ready
    report lists ``MOVE`` for ``WORKLOAD`` (and an older ready report that lists another)."""
    tenant, conn, headers = await connected(client, login, owner_sql)
    owner_sql("UPDATE cloud_connection SET map_access = 'on' WHERE id = %s", conn)
    snapshot, group = uuid.uuid4(), uuid.uuid4()
    owner_sql(
        "INSERT INTO map_snapshot (id, tenant_id, connection_id, status, collector_version) "
        "VALUES (%s, %s, %s, 'succeeded', 'test')",
        snapshot,
        tenant,
        conn,
    )
    owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, confirmed_at, confirmed_without_edit) VALUES (%s, %s, %s, 'stack:shop', "
        "'shop', 'stack', '{}', 'confirmed', now(), true)",
        group,
        tenant,
        conn,
    )
    for age, move, status in (("2 hours", "T9", "ready"), ("1 hour", MOVE, "ready")):
        rid = uuid.uuid4()
        owner_sql(
            "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status, created_at) "
            "VALUES (%s, %s, %s, %s, %s, now() - CAST(%s AS interval))",
            rid,
            tenant,
            group,
            snapshot,
            status,
            age,
        )
        owner_sql(
            "INSERT INTO map_move_eval (tenant_id, report_id, workload_id, move_id, status) "
            "VALUES (%s, %s, %s, %s, 'listed')",
            tenant,
            rid,
            WORKLOAD,
            move,
        )
    # A newer report still running lists nothing yet: the latest *ready* one counts.
    owner_sql(
        "INSERT INTO map_report (id, tenant_id, group_id, snapshot_id, status) "
        "VALUES (%s, %s, %s, %s, 'running')",
        uuid.uuid4(),
        tenant,
        group,
        snapshot,
    )
    deploy_on(monkeypatch, tenant)
    return tenant, str(group), headers, str(conn)


def done_path(tenant: str, group: str, move: str = MOVE) -> str:
    return f"/v1/tenants/{tenant}/map/applications/{group}/moves/{move}/done"


def done_rows(owner_sql, group: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT workload_id, move_id, done_by, done_at, actual_engineer_days FROM map_move_done "
        "WHERE group_id = %s ORDER BY workload_id, move_id",
        group,
    )


def audits(owner_sql, tenant: str, action: str) -> list[tuple[Any, ...]]:  # type: ignore[no-untyped-def]
    return owner_sql(
        "SELECT target_id, before, after FROM audit_log WHERE tenant_id = %s AND action = %s "
        "ORDER BY id",
        tenant,
        action,
    )


def _write(name: str, value: Any, ids: dict[str, str]) -> None:
    path = WEB_FIXTURES / name
    path.write_text(json.dumps(stable(value, ids), indent=2, sort_keys=True) + "\n", "utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))


# --- Mark as done ------------------------------------------------------------------------------


async def test_mark_done_records_and_calls_nothing(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, aws_calls
) -> None:
    tenant, group, admin, _ = await ready_app(client, login, owner_sql, monkeypatch)
    member = await as_role(client, login, owner_sql, tenant, "member")
    body = {"workloadId": WORKLOAD, "done": True}
    r = await client.post(done_path(tenant, group), headers=member, json=body)
    assert (r.status_code, r.content) == (204, b"")
    [(workload, move, by, at, actual)] = done_rows(owner_sql, group)
    assert (workload, move, actual) == (WORKLOAD, MOVE, None)
    me = (await client.get("/v1/me", headers=member)).json()["id"]
    assert str(by) == me and at is not None
    [(target, before, after)] = audits(owner_sql, tenant, "costmap.move_done")
    assert target == group
    assert before is None
    assert after == {"workloadId": WORKLOAD, "moveId": MOVE, "done": True}
    # Twice: nothing changes and nothing is audited again.
    r = await client.post(done_path(tenant, group), headers=admin, json=body)
    assert r.status_code == 204
    assert len(done_rows(owner_sql, group)) == 1
    assert len(audits(owner_sql, tenant, "costmap.move_done")) == 1
    # Undone by an admin: the row goes, audited.
    r = await client.post(done_path(tenant, group), headers=admin, json={**body, "done": False})
    assert r.status_code == 204
    assert done_rows(owner_sql, group) == []
    *_, (_, _, undone) = audits(owner_sql, tenant, "costmap.move_done")
    assert undone == {"workloadId": WORKLOAD, "moveId": MOVE, "done": False}
    assert aws_calls == [], f"AWS was touched: {aws_calls}"
    # Unknown fields are refused.
    r = await client.post(done_path(tenant, group), headers=admin, json={**body, "x": 1})
    assert r.status_code == 422
    # The capture: the request the web sends and the answer.
    _write(
        "deploy.done.json",
        {"request": body, "status": 204},
        {},
    )


async def test_mark_done_unknown_move_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, group, admin, _ = await ready_app(client, login, owner_sql, monkeypatch)
    for path, workload in (
        (done_path(tenant, group, "T7"), WORKLOAD),  # no such move in the report
        (done_path(tenant, group, "T9"), WORKLOAD),  # only in an older report
        (done_path(tenant, group), OTHER_WORKLOAD),  # not this workload's move
        (done_path(tenant, str(uuid.uuid4())), WORKLOAD),  # no such application
    ):
        r = await client.post(path, headers=admin, json={"workloadId": workload, "done": True})
        assert r.status_code == 404, (path, workload, r.text)
    # No ready report at all: 404 too.
    owner_sql("DELETE FROM map_report WHERE group_id = %s AND status = 'ready'", group)
    r = await client.post(
        done_path(tenant, group), headers=admin, json={"workloadId": WORKLOAD, "done": True}
    )
    assert r.status_code == 404
    assert done_rows(owner_sql, group) == []
    assert audits(owner_sql, tenant, "costmap.move_done") == []


async def test_mark_done_viewer_403(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, group, _, _ = await ready_app(client, login, owner_sql, monkeypatch)
    viewer = await as_role(client, login, owner_sql, tenant, "viewer")
    body = {"workloadId": WORKLOAD, "done": True}
    r = await client.post(done_path(tenant, group), headers=viewer, json=body)
    assert r.status_code == 403
    assert done_rows(owner_sql, group) == []


async def test_mark_done_404_when_deploy_off(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, group, admin, _ = await ready_app(client, login, owner_sql, monkeypatch)
    body = {"workloadId": WORKLOAD, "done": True}
    monkeypatch.setattr(get_settings(), "costmap_deploy", False)
    r = await client.post(done_path(tenant, group), headers=admin, json=body)
    assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
    monkeypatch.setattr(get_settings(), "costmap_deploy", True)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", str(uuid.uuid4()))
    r = await client.post(done_path(tenant, group), headers=admin, json=body)
    assert (r.status_code, r.json()) == (404, NOT_AVAILABLE)
    assert done_rows(owner_sql, group) == []


async def test_mark_done_cross_tenant_404(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    tenant, group, _, _ = await ready_app(client, login, owner_sql, monkeypatch)
    tenant_b, _, headers_b = await connected(client, login, owner_sql)
    monkeypatch.setattr(get_settings(), "costmap_deploy_workspaces", f"{tenant},{tenant_b}")
    body = {"workloadId": WORKLOAD, "done": True}
    for path in (done_path(tenant_b, group), done_path(tenant, group)):
        r = await client.post(path, headers=headers_b, json=body)
        assert r.status_code == 404, path
    assert done_rows(owner_sql, group) == []


# --- The team day rate (X11) -------------------------------------------------------------------


async def test_day_rate_admin_only_and_audited(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    admin = await login()
    r = await client.post("/v1/tenants", json={"name": "Rate", "countryCode": "NG"}, headers=admin)
    tenant = r.json()["id"]
    path = f"/v1/tenants/{tenant}"
    rate = {"engineerDayCost": "400000.00", "engineerDayCurrency": "NGN"}
    member = await as_role(client, login, owner_sql, tenant, "member")
    assert (await client.patch(path, headers=member, json=rate)).status_code == 403
    for bad in (
        {"engineerDayCost": "400000"},  # one without the other
        {"engineerDayCurrency": "NGN"},
        {"engineerDayCost": "400000", "engineerDayCurrency": None},
        {"engineerDayCost": None, "engineerDayCurrency": "NGN"},
        {"engineerDayCost": "400000", "engineerDayCurrency": "EUR"},  # not a day-rate currency
        {"engineerDayCost": "0", "engineerDayCurrency": "USD"},
        {"engineerDayCost": "-5", "engineerDayCurrency": "USD"},
        {"engineerDayCost": "12.345", "engineerDayCurrency": "USD"},
        {"engineerDayCost": "10000000000", "engineerDayCurrency": "USD"},
    ):
        r = await client.patch(path, headers=admin, json=bad)
        assert r.status_code == 422, (bad, r.text)
    assert owner_sql(
        "SELECT engineer_day_cost, engineer_day_currency FROM tenant WHERE id = %s", tenant
    ) == [(None, None)]
    r = await client.patch(path, headers=admin, json=rate)
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["engineerDayCost"], got["engineerDayCurrency"]) == ("400000.00", "NGN")
    assert owner_sql(
        "SELECT engineer_day_cost, engineer_day_currency FROM tenant WHERE id = %s", tenant
    ) == [(Decimal("400000.00"), "NGN")]
    viewer = await as_role(client, login, owner_sql, tenant, "viewer")
    seen = (await client.get(path, headers=viewer)).json()
    assert (seen["engineerDayCost"], seen["engineerDayCurrency"]) == ("400000.00", "NGN")
    _write("tenant.dayrate.json", got, {})
    # Clearing: null for both.
    r = await client.patch(
        path, headers=admin, json={"engineerDayCost": None, "engineerDayCurrency": None}
    )
    assert r.status_code == 200, r.text
    assert (r.json()["engineerDayCost"], r.json()["engineerDayCurrency"]) == (None, None)
    # The name alone leaves the rate as it is.
    await client.patch(path, headers=admin, json=rate)
    r = await client.patch(path, headers=admin, json={"name": "Rate 2"})
    assert r.json()["engineerDayCost"] == "400000.00"
    updates = [
        (before, after)
        for _, before, after in audits(owner_sql, tenant, "tenant.updated")
        if "engineer_day_cost" in after
    ]
    assert updates == [
        (
            {"engineer_day_cost": None, "engineer_day_currency": None},
            {"engineer_day_cost": "400000.00", "engineer_day_currency": "NGN"},
        ),
        (
            {"engineer_day_cost": "400000.00", "engineer_day_currency": "NGN"},
            {"engineer_day_cost": None, "engineer_day_currency": None},
        ),
        (
            {"engineer_day_cost": None, "engineer_day_currency": None},
            {"engineer_day_cost": "400000.00", "engineer_day_currency": "NGN"},
        ),
    ]


async def test_day_rate_has_no_default(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    admin = await login()
    r = await client.post("/v1/tenants", json={"name": "New", "countryCode": "GB"}, headers=admin)
    assert r.status_code == 201
    created = r.json()
    assert (created["engineerDayCost"], created["engineerDayCurrency"]) == (None, None)
    got = (await client.get(f"/v1/tenants/{created['id']}", headers=admin)).json()
    assert (got["engineerDayCost"], got["engineerDayCurrency"]) == (None, None)
    defaults = owner_sql(
        "SELECT column_name, column_default FROM information_schema.columns "
        "WHERE table_name = 'tenant' AND column_name LIKE 'engineer_day_%%' ORDER BY 1"
    )
    assert defaults == [("engineer_day_cost", None), ("engineer_day_currency", None)]
    # A report without a day rate gives the decisions none (Q11): no one-off cost, no payback.
    read, rates = fixed_asg_read()
    assert read.day_rate is None
    [ctx] = work_out(read, rates, load_catalogue(), load_moves()).contexts
    assert ctx.day_rate_usd is None
    priced = replace(
        read,
        day_rate=DayRate(Decimal("400"), "GBP", Decimal("0.8"), DAY1.date(), False, Decimal("500")),
    )
    [ctx] = work_out(priced, rates, load_catalogue(), load_moves()).contexts
    assert ctx.day_rate_usd == Decimal("500")


def test_day_rate_conversion_is_exact() -> None:
    """Local per USD: USD = amount / rate, quantised once to 6 dp (half-even)."""
    got = deploy_jobs.day_rate_of(Decimal("400000.00"), "NGN", Decimal("1600"), DAY1.date(), False)
    assert got.usd == Decimal("250.000000")
    got = deploy_jobs.day_rate_of(Decimal("100.00"), "NGN", Decimal("3"), DAY1.date(), True)
    assert got.usd == Decimal("33.333333") and got.estimated
    usd = deploy_jobs.day_rate_of(Decimal("750.00"), "USD", Decimal("1"), DAY1.date(), False)
    assert usd.usd == Decimal("750.000000")
    assert deploy_jobs.day_rate_of(Decimal("1"), "NGN", None, DAY1.date(), False).usd is None


async def test_day_rate_converted_at_report_rate(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    owner_sql(
        "UPDATE tenant SET engineer_day_cost = 400000, engineer_day_currency = 'NGN' WHERE id = %s",
        w.tenant,
    )
    fx_id, later_id = uuid.uuid4(), uuid.uuid4()
    # The rate for the report day; a later one must not be used.
    owner_sql(
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) VALUES "
        "(%s, 'NGN', %s, 'official', 1600, 'manual', (SELECT id FROM app_user ORDER BY "
        "created_at LIMIT 1)), (%s, 'NGN', %s, 'official', 2000, 'manual', (SELECT id FROM "
        "app_user ORDER BY created_at LIMIT 1))",
        fx_id,
        DAY1.date(),
        later_id,
        DAY1.date() + timedelta(days=1),
    )
    seen: list[Decimal | None] = []
    real = deploy_jobs.work_out

    def spy(read: Any, *args: Any, **kwargs: Any) -> Any:
        got = real(read, *args, **kwargs)
        seen.extend(c.day_rate_usd for c in got.contexts)
        return got

    monkeypatch.setattr(deploy_jobs, "work_out", spy)
    try:
        assert await report(w, group) == "ready"
        [(day_rate, first_hash)] = owner_sql(
            "SELECT day_rate, facts_hash FROM map_report WHERE group_id = %s", group
        )
        assert day_rate == {
            "amount": "400000.00",
            "currency": "NGN",
            "rate": "1600",
            "rate_date": DAY1.date().isoformat(),
            "estimated": False,
            "usd": "250.000000",
            "reason": None,
        }
        assert seen and set(seen) == {Decimal("250.000000")}
        # The day rate is a fact of the report (S49): a new rate, a new hash.
        owner_sql("UPDATE tenant SET engineer_day_cost = 480000 WHERE id = %s", w.tenant)
        assert await report(w, group, DAY1 + timedelta(minutes=5)) == "ready"
        hashes = owner_sql(
            "SELECT facts_hash, day_rate ->> 'usd' FROM map_report WHERE group_id = %s "
            "ORDER BY created_at, id",
            group,
        )
        assert [h[1] for h in hashes] == ["250.000000", "300.000000"]
        assert bytes(hashes[1][0]) != bytes(first_hash)
    finally:
        owner_sql("DELETE FROM fx_rate WHERE id = ANY(%s)", [fx_id, later_id])
        clear(owner_sql, w)


async def test_report_without_day_rate_records_none(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    w, group = await profiled(client, login, owner_sql, monkeypatch)
    try:
        assert await report(w, group) == "ready"
        assert owner_sql("SELECT day_rate FROM map_report WHERE group_id = %s", group) == [(None,)]
    finally:
        clear(owner_sql, w)


# --- #176 review: lock order and tenant scope ---------------------------------------------------


async def test_mark_done_waits_for_the_connection_lock(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """The route takes the connection's group lock before it reads or writes the move rows
    (lock order: advisory lock first), so it waits while a regroup or report holds it."""
    tenant, group, admin, conn = await ready_app(client, login, owner_sql, monkeypatch)
    body = {"workloadId": WORKLOAD, "done": True}
    async with get_sessionmaker()() as holder, holder.begin():
        await scope(holder, tenant_id=uuid.UUID(tenant))
        await build.lock_connection(holder, uuid.UUID(conn))
        post = asyncio.create_task(client.post(done_path(tenant, group), headers=admin, json=body))
        await asyncio.sleep(1.5)
        assert not post.done()
        assert done_rows(owner_sql, group) == []
    assert (await post).status_code == 204
    assert len(done_rows(owner_sql, group)) == 1


async def test_mark_done_reads_the_group_again_under_the_lock(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    """A change that held the lock (here: the map turned off) is seen after the lock: 404
    "Group not found", and nothing is recorded."""
    tenant, group, admin, conn = await ready_app(client, login, owner_sql, monkeypatch)
    lock = build.lock_connection

    async def lock_then_turn_off(db: Any, connection_id: uuid.UUID) -> None:
        await lock(db, connection_id)
        owner_sql("UPDATE cloud_connection SET map_access = 'off' WHERE id = %s", conn)

    monkeypatch.setattr(build, "lock_connection", lock_then_turn_off)
    body = {"workloadId": WORKLOAD, "done": True}
    r = await client.post(done_path(tenant, group), headers=admin, json=body)
    assert (r.status_code, r.json()["title"]) == (404, "Group not found")
    assert done_rows(owner_sql, group) == []


def test_move_done_statements_name_the_tenant() -> None:
    """Every statement on map_move_done also filters or sets tenant_id (RLS aside)."""
    src = inspect.getsource(deploy_routes)
    for name in ("MARK_DONE", "MARK_NOT_DONE"):
        sql = str(getattr(deploy_routes, name))
        assert "map_move_done" in sql and "tenant_id" in sql, name
    assert "MARK_NOT_DONE, keys)" not in src  # the tenant is passed to the delete


async def test_day_rate_without_a_valid_rate_says_why(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, cw
) -> None:
    """#176 review: a manual NGN rate exists but none is valid for the report day (too old to
    carry forward), so the day rate can't be converted. The report keeps the amount and says
    why, rather than dropping it silently."""
    from cloudoptics.costmap.report.copy import DAY_RATE_REASON

    w, group = await profiled(client, login, owner_sql, monkeypatch)
    owner_sql(
        "UPDATE tenant SET engineer_day_cost = 400000, engineer_day_currency = 'NGN' WHERE id = %s",
        w.tenant,
    )
    old = uuid.uuid4()
    owner_sql(
        "INSERT INTO fx_rate (id, currency, rate_date, basis, rate, source, entered_by) VALUES "
        "(%s, 'NGN', %s, 'official', 1600, 'manual', (SELECT id FROM app_user ORDER BY "
        "created_at LIMIT 1))",
        old,
        DAY1.date() - timedelta(days=30),
    )
    try:
        assert await report(w, group) == "ready"
        [(day_rate,)] = owner_sql("SELECT day_rate FROM map_report WHERE group_id = %s", group)
        assert day_rate["amount"] == "400000.00" and day_rate["currency"] == "NGN"
        assert day_rate["rate"] is None and day_rate["usd"] is None
        assert day_rate["reason"] == "fx_rate_missing"
        assert "US dollars" in DAY_RATE_REASON["fx_rate_missing"]
    finally:
        owner_sql("DELETE FROM fx_rate WHERE id = %s", old)
        clear(owner_sql, w)
