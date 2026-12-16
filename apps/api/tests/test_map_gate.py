"""The stage 5a exit gate for Cloudoptics staff (cost map stage 4 Task 1; founder F2 and S4-F2).

``GET /v1/admin/analytics/map-gate``: staff with MFA only, counts only, across every workspace
except those named in ``map_gate_excluded_workspaces`` (Cloudoptics' own and test
workspaces). The cross-workspace read goes through migration 0059's ``analytics_read`` policy,
which needs the scope the staff dependency opens.

The test database is shared by the whole session, so decisions here are dated in the future
and read with ``since`` (other tests' groups, decided now, never enter), and each test checks
what its own rows add (``delta``). Exact scores use a window no other test writes to.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from httpx import AsyncClient
from test_analytics import staff_email  # noqa: F401 - pytest fixture
from test_cross_tenant import as_app  # noqa: F401 - pytest fixture
from test_ingestion import connected

from cloudoptics.costmap.gate import GateRow, exit_gate
from cloudoptics.platform.settings import get_settings

PATH = "/v1/admin/analytics/map-gate"
SINCE = "2099-01-01"
EARLY = datetime(2099, 1, 10, 12, tzinfo=UTC)
LATE = datetime(2099, 6, 10, 12, tzinfo=UTC)
KEYS = {
    "since",
    "confirmedWithoutEdit",
    "decided",
    "score",
    "threshold",
    "met",
    "workspaces",
    "bySignal",
}


def add_group(  # type: ignore[no-untyped-def]
    owner_sql,
    tenant: str,
    connection: str,
    signal: str,
    status: str,
    clean: bool | None = None,
    at: datetime = EARLY,
    merged_into: str | None = None,
) -> str:
    gid = str(uuid.uuid4())
    owner_sql(
        "INSERT INTO map_group (id, tenant_id, connection_id, seed_key, name, signal, rules, "
        "status, shared, confirmed_at, confirmed_without_edit, rejected_at, merged_into) "
        "VALUES (%s, %s, %s, %s, 'g', %s, '{}'::jsonb, %s, %s, %s, %s, %s, %s)",
        gid,
        tenant,
        connection,
        f"seed-{gid}",
        signal,
        status,
        signal == "shared",
        at if status == "confirmed" else None,
        clean,
        at if status == "rejected" else None,
        merged_into,
    )
    return gid


async def two_workspaces(client: AsyncClient, login, owner_sql) -> tuple[Any, Any]:  # type: ignore[no-untyped-def]
    """A: 2 clean confirms, 1 edited confirm, 1 rejected, 1 merged away, plus a manual and a
    shared group and an undecided suggestion (none of those count). B: 1 clean, 1 rejected."""
    a_t, a_c, _ = await connected(client, login, owner_sql)
    b_t, b_c, _ = await connected(client, login, owner_sql)
    target = add_group(owner_sql, a_t, a_c, "stack", "confirmed", True)
    add_group(owner_sql, a_t, a_c, "tag", "confirmed", True)
    add_group(owner_sql, a_t, a_c, "stack", "confirmed", False)
    add_group(owner_sql, a_t, a_c, "component", "rejected")
    add_group(owner_sql, a_t, a_c, "tag", "rejected", merged_into=target)
    add_group(owner_sql, a_t, a_c, "manual", "confirmed")
    add_group(owner_sql, a_t, a_c, "shared", "confirmed")
    add_group(owner_sql, a_t, a_c, "awsApplication", "suggested")
    add_group(owner_sql, b_t, b_c, "awsApplication", "confirmed", True)
    add_group(owner_sql, b_t, b_c, "stack", "rejected")
    return (a_t, a_c), (b_t, b_c)


def delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    return {
        "confirmedWithoutEdit": after["confirmedWithoutEdit"] - before["confirmedWithoutEdit"],
        "decided": after["decided"] - before["decided"],
        "workspaces": after["workspaces"] - before["workspaces"],
        "bySignal": {
            k: {f: v[f] - before["bySignal"][k][f] for f in v} for k, v in after["bySignal"].items()
        },
    }


async def gate(client: AsyncClient, headers: dict[str, str], since: str | None = SINCE) -> Any:
    r = await client.get(PATH, headers=headers, params={"since": since} if since else {})
    assert r.status_code == 200, r.text
    return r.json()


async def test_gate_counts_match_exit_gate(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    staff = await login(staff_email, mfa=True)
    before = await gate(client, staff)
    await two_workspaces(client, login, owner_sql)
    g = delta(before, await gate(client, staff))
    rows = [
        GateRow(signal, status, clean, merged)
        for signal, status, clean, merged in [
            ("stack", "confirmed", True, None),
            ("tag", "confirmed", True, None),
            ("stack", "confirmed", False, None),
            ("component", "rejected", None, None),
            ("tag", "rejected", None, "x"),
            ("manual", "confirmed", None, None),
            ("shared", "confirmed", None, None),
            ("awsApplication", "suggested", None, None),
            ("awsApplication", "confirmed", True, None),
            ("stack", "rejected", None, None),
        ]
    ]
    expected = exit_gate(rows)
    assert (g["confirmedWithoutEdit"], g["decided"]) == (expected.confirmed_without_edit, 7)
    assert expected.confirmed_without_edit == 3 and expected.decided == 7
    assert g["workspaces"] == 2


async def test_gate_score_and_threshold(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    """The only test deciding in 2500: its window holds its own rows alone."""
    t, c, _ = await connected(client, login, owner_sql)
    at = datetime(2500, 1, 2, 12, tzinfo=UTC)
    for clean in (True, True, True, False):
        add_group(owner_sql, t, c, "stack", "confirmed", clean, at=at)
    for _ in range(3):
        add_group(owner_sql, t, c, "tag", "rejected", at=at)
    g = await gate(client, await login(staff_email, mfa=True), since="2500-01-01")
    assert (g["confirmedWithoutEdit"], g["decided"], g["workspaces"]) == (3, 7, 1)
    assert Decimal(g["score"]) == Decimal("0.4286")  # 3/7, 4 dp, half even
    assert Decimal(g["threshold"]) == Decimal("0.80") and g["met"] is False
    assert g["since"] == "2500-01-01"
    for _ in range(25):
        add_group(owner_sql, t, c, "tag", "confirmed", True, at=at)
    g = await gate(client, await login(staff_email, mfa=True), since="2500-01-01")
    assert Decimal(g["score"]) == Decimal("0.8750") and g["met"] is True  # 28/32


async def test_gate_score_none_when_nothing_decided(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    staff_email: str,  # noqa: F811
) -> None:
    g = await gate(client, await login(staff_email, mfa=True), since="4000-01-01")
    assert (g["decided"], g["score"], g["met"], g["workspaces"]) == (0, None, None, 0)


async def test_gate_since_filters_by_decision_time(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    staff = await login(staff_email, mfa=True)
    windows = ("2200-01-01", "2200-03-02", None)
    before = [await gate(client, staff, since=w) for w in windows]
    t, c, _ = await connected(client, login, owner_sql)

    def day(y: int, m: int, d: int) -> datetime:
        return datetime(y, m, d, 12, tzinfo=UTC)

    add_group(owner_sql, t, c, "stack", "confirmed", True, at=day(2199, 12, 31))
    add_group(owner_sql, t, c, "stack", "confirmed", True, at=day(2200, 3, 1))
    add_group(owner_sql, t, c, "tag", "rejected", at=day(2200, 3, 2))
    add_group(owner_sql, t, c, "tag", "suggested")
    after = [await gate(client, staff, since=w) for w in windows]
    got = [delta(b, a) for b, a in zip(before, after, strict=True)]
    assert [(g["confirmedWithoutEdit"], g["decided"]) for g in got] == [(1, 2), (0, 1), (2, 3)]
    assert after[2]["since"] is None


async def test_gate_excludes_configured_workspaces(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
    monkeypatch,
) -> None:
    """Founder S4-F2 (16 Dec 2026): every workspace except Cloudoptics' own and test ones,
    named in one setting."""
    staff = await login(staff_email, mfa=True)
    before = await gate(client, staff)
    (a_t, _), (b_t, _) = await two_workspaces(client, login, owner_sql)
    monkeypatch.setattr(get_settings(), "map_gate_excluded_workspaces", f" {a_t} ,")
    g = delta(before, await gate(client, staff))
    assert (g["confirmedWithoutEdit"], g["decided"], g["workspaces"]) == (1, 2, 1)
    monkeypatch.setattr(get_settings(), "map_gate_excluded_workspaces", f"{a_t},{b_t}")
    g = delta(before, await gate(client, staff))
    assert (g["decided"], g["workspaces"]) == (0, 0)


def test_excluded_workspaces_setting_is_validated() -> None:
    from cloudoptics.platform.settings import Settings

    good = str(uuid.uuid4())
    s = Settings(map_gate_excluded_workspaces=f"{good}, ")
    assert s.map_gate_excluded == (uuid.UUID(good),)
    with pytest.raises(ValueError, match="map_gate_excluded_workspaces"):
        Settings(map_gate_excluded_workspaces="not-a-uuid")


async def test_gate_by_signal(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    staff = await login(staff_email, mfa=True)
    before = await gate(client, staff)
    await two_workspaces(client, login, owner_sql)
    g = delta(before, await gate(client, staff))
    assert g["bySignal"] == {
        "awsApplication": {"confirmedWithoutEdit": 1, "decided": 1},
        "stack": {"confirmedWithoutEdit": 1, "decided": 3},
        "tag": {"confirmedWithoutEdit": 1, "decided": 2},
        "component": {"confirmedWithoutEdit": 0, "decided": 1},
    }


async def test_gate_staff_only_and_needs_mfa(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    _, _, owner = await connected(client, login, owner_sql)
    assert (await client.get(PATH, headers=owner)).status_code == 403
    assert (await client.get(PATH, headers=await login(mfa=True))).status_code == 403
    r = await client.get(PATH, headers=await login(staff_email))
    assert r.status_code == 401 and r.json()["code"] == "mfa_required"
    assert (await client.get(PATH)).status_code == 401


async def test_gate_names_no_workspace(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    staff_email: str,  # noqa: F811
) -> None:
    (a_t, a_c), (b_t, b_c) = await two_workspaces(client, login, owner_sql)
    g = await gate(client, await login(staff_email, mfa=True))
    assert set(g) == KEYS
    raw = json.dumps(g)
    for value in (a_t, a_c, b_t, b_c):
        assert value not in raw


async def test_map_group_unreadable_across_workspaces_without_scope(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    as_app: psycopg.Connection,  # noqa: F811
) -> None:
    (a_t, _), (b_t, _) = await two_workspaces(client, login, owner_sql)
    read = "SELECT count(*) FROM map_group WHERE tenant_id = %s"
    with as_app.transaction(force_rollback=True):
        as_app.execute("SELECT set_config('app.tenant_id', %s, true)", (b_t,))
        assert as_app.execute(read, (a_t,)).fetchone() == (0,)
        # Writes stay refused even inside the staff read scope.
        as_app.execute("SELECT set_config('app.analytics_read', 'on', true)")
        assert as_app.execute(read, (a_t,)).fetchone() == (8,)
        update = "UPDATE map_group SET name = 'x' WHERE tenant_id = %s"
        assert as_app.execute(update, (a_t,)).rowcount == 0
