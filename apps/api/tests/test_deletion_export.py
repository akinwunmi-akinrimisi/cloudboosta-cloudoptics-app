"""Return before deletion (DPA, UK GDPR Art 28(3)(g); ADR-027): while a workspace waits to
be deleted, an admin can export all of its data in one step."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from httpx import AsyncClient
from test_anomalies import cost
from test_budgets import workspace
from test_digest import member

from cloudoptics.exports import routes as export_routes
from cloudoptics.exports import service


async def test_3a_4_an_admin_exports_everything_before_the_deletion(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, connection = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    first, last = date(2025, 4, 1), date(2026, 9, 1)
    cost(owner_sql, tenant, connection, first, 10)
    cost(owner_sql, tenant, connection, last, 3)
    url = f"/v1/tenants/{tid}/deletion/export"

    r = await client.post(url, headers=admin)
    assert r.status_code == 404 and r.json()["code"] == "no_deletion_scheduled"

    scheduled = await client.post(
        f"/v1/tenants/{tid}/deletion", json={"confirmName": tenant["name"]}, headers=admin
    )
    assert scheduled.status_code == 202, scheduled.text
    _, viewer = await member(client, login, owner_sql, tenant, "viewer")
    assert (await client.post(url, headers=viewer)).status_code == 403

    r = await client.post(url, headers=admin)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["deleteAt"] == scheduled.json()["deletion"]["scheduledFor"]
    kinds = [e["kind"] for e in body["exports"]]
    assert kinds == ["costs", "costs", "recommendations", "anomalies", "budgets"]
    windows = [(e["params"]["start"], e["params"]["end"]) for e in body["exports"][:2]]
    split = first + timedelta(days=service.MAX_COST_DAYS - 1)
    today = datetime.now(UTC).date()
    assert windows == [
        (first.isoformat(), split.isoformat()),
        ((split + timedelta(days=1)).isoformat(), today.isoformat()),
    ]
    assert body["exports"][0]["params"]["groupBy"] == ["service", "account", "region"]
    assert body["exports"][0]["params"]["granularity"] == "day"
    assert body["exports"][2]["params"]["status"] == "all"
    assert body["exports"][3]["params"]["days"] == 400

    files = []
    for e in body["exports"][:2]:
        done = (await client.get(f"/v1/tenants/{tid}/exports/{e['id']}", headers=admin)).json()
        assert done["status"] == "succeeded", done
        csv = await client.get(done["downloadUrl"], headers=admin)
        assert csv.status_code == 200
        files.append(csv.content.decode("utf-8"))
    assert first.isoformat() in files[0] and last.isoformat() in files[1]


async def test_3a_4_the_full_export_counts_against_the_hourly_limit(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql
) -> None:
    tenant, admin, _ = await workspace(client, login, owner_sql)
    tid = tenant["id"]
    r = await client.post(
        f"/v1/tenants/{tid}/deletion", json={"confirmName": tenant["name"]}, headers=admin
    )
    assert r.status_code == 202
    for _ in range(export_routes.EXPORTS_PER_HOUR - 2):
        made = await client.post(
            f"/v1/tenants/{tid}/exports", json={"kind": "budgets"}, headers=admin
        )
        assert made.status_code == 201, made.text
    before = owner_sql("SELECT count(*) FROM export_job WHERE tenant_id = %s", tid)

    r = await client.post(f"/v1/tenants/{tid}/deletion/export", headers=admin)

    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    assert owner_sql("SELECT count(*) FROM export_job WHERE tenant_id = %s", tid) == before
