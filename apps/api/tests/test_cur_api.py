"""PRD v2 CUR (currency switch): the per-person choice, the rates the web converts with, the
workspace's "bills paid in" currency and the ETag that changes with the choice.

``fx_rate`` is global and shared by the test session, so each test uses its own dates.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from test_budgets import spend, workspace
from test_cur_rates import add_rates
from test_identity import create_tenant


async def set_currency(client: AsyncClient, headers: dict[str, str], currency: str) -> dict:  # type: ignore[type-arg]
    r = await client.patch("/v1/me", json={"currency": currency}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


async def test_cur_ac2_every_new_user_starts_on_usd(client: AsyncClient, login) -> None:
    headers = await login()
    me = (await client.get("/v1/me", headers=headers)).json()
    assert me["currency"] == "USD"
    # A Nigerian workspace does not change the person's view.
    await create_tenant(client, headers, countryCode="NG")
    assert (await client.get("/v1/me", headers=headers)).json()["currency"] == "USD"


async def test_cur_ac3_choice_saved_per_user(client: AsyncClient, login) -> None:
    email = "cur-ac3@example.com"
    first_device = await login(email)
    other = await login()
    assert (await set_currency(client, first_device, "NGN"))["currency"] == "NGN"
    # The same person signing in again (another device, a new token) sees their choice.
    second_device = await login(email)
    assert (await client.get("/v1/me", headers=second_device)).json()["currency"] == "NGN"
    # Nobody else's view changes.
    assert (await client.get("/v1/me", headers=other)).json()["currency"] == "USD"
    assert (await set_currency(client, second_device, "GBP"))["currency"] == "GBP"
    assert (await client.get("/v1/me", headers=first_device)).json()["currency"] == "GBP"
    # Only the three currencies of the switch.
    for bad in ("EUR", "ngn", "KES", ""):
        r = await client.patch("/v1/me", json={"currency": bad}, headers=first_device)
        assert r.status_code == 422, bad


async def test_cur_ac9_workspace_currency_is_bills_paid_in(client: AsyncClient, login) -> None:
    headers = await login()
    tenant = await create_tenant(client, headers, countryCode="NG")
    assert tenant["paidInCurrency"] == "NGN"
    assert "displayCurrency" not in tenant
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}", json={"paidInCurrency": "USD"}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["paidInCurrency"] == "USD"
    r = await client.patch(
        f"/v1/tenants/{tenant['id']}", json={"paidInCurrency": "XXX"}, headers=headers
    )
    assert r.status_code == 422


async def test_cur_ac9_previous_release_keeps_reading_display_currency(
    client: AsyncClient, login, owner_sql
) -> None:
    """Expand only: the old column follows the new one until the contract step."""
    headers = await login()
    tenant = await create_tenant(client, headers, countryCode="NG", paidInCurrency="GBP")
    await client.patch(
        f"/v1/tenants/{tenant['id']}", json={"paidInCurrency": "USD"}, headers=headers
    )
    rows = owner_sql(
        "SELECT display_currency, paid_in_currency FROM tenant WHERE id = %s", tenant["id"]
    )
    assert rows == [("USD", "USD")]


def _days(view: dict[str, Any]) -> dict[str, Any]:
    return {d["date"]: d["quote"] for d in view["days"]}


async def test_cur_ac6_ac7_rate_view_for_the_viewer(client: AsyncClient, login, owner_sql) -> None:
    tenant, headers, connection = await workspace(client, login, owner_sql)
    base = f"/v1/tenants/{tenant['id']}/fx/view"
    d = date(2024, 3, 1)
    add_rates(
        owner_sql,
        [
            ("NGN", d, "official", "1500", "manual"),
            ("NGN", d + timedelta(days=1), "official", "1600", "manual"),
            ("GBP", d, "official", "0.8", "manual"),
        ],
    )
    spend(owner_sql, tenant, connection, d, "111122223333", 10.0)
    spend(owner_sql, tenant, connection, d + timedelta(days=1), "111122223333", 30.0)
    # Credits do not weigh the month's rate (they would pull it anywhere near zero).
    spend(owner_sql, tenant, connection, d, "111122223333", -9.0, "Credit")
    window = {"from": "2024-03-01", "to": "2024-03-03", "today": "2024-03-03"}

    usd = (await client.get(base, params=window, headers=headers)).json()
    assert usd["currency"] == "USD"
    assert usd["latest"]["rate"] == "1.000000" and usd["days"] == [] and usd["months"] == []

    await set_currency(client, headers, "NGN")
    view = (await client.get(base, params=window, headers=headers)).json()
    assert (view["currency"], view["basis"], view["bases"]) == ("NGN", "official", ["official"])
    days = _days(view)
    assert days["2024-03-01"] == {
        "rate": "1500.000000",
        "rateDate": "2024-03-01",
        "basis": "official",
        "source": "manual",
        "estimated": False,
    }
    assert days["2024-03-03"]["rateDate"] == "2024-03-02"
    assert days["2024-03-03"]["estimated"] is True
    # The latest rate is today's (pinned here): the 2nd's, carried forward.
    assert view["latest"]["rate"] == "1600.000000" and view["latest"]["estimated"] is True
    (march,) = view["months"]
    # (10 x 1500 + 30 x 1600) / 40, by spend before credits; the carried-forward 3rd had no
    # spend, so the month's rate is not estimated.
    assert march == {
        "month": "2024-03",
        "from": "2024-03-01",
        "to": "2024-03-03",
        "rate": "1575.000000",
        "estimated": False,
        "basis": "official",
        "weighted": True,
    }

    await set_currency(client, headers, "GBP")
    gbp = (await client.get(base, params=window, headers=headers)).json()
    assert gbp["currency"] == "GBP" and _days(gbp)["2024-03-01"]["rate"] == "0.800000"
    # Fail closed: GBP has no rate on the 2nd and 3rd... it carries the 1st forward, but not
    # beyond five days.
    later = (
        await client.get(
            base,
            params={"from": "2024-03-07", "to": "2024-03-08", "today": "2024-03-08"},
            headers=headers,
        )
    ).json()
    assert later["latest"] is None
    assert _days(later) == {"2024-03-07": None, "2024-03-08": None}


async def test_cur_ac6_rate_view_limits(client: AsyncClient, login) -> None:
    headers = await login()
    tenant = await create_tenant(client, headers)
    base = f"/v1/tenants/{tenant['id']}/fx/view"
    r = await client.get(base, params={"from": "2024-01-01", "to": "2025-06-01"}, headers=headers)
    assert r.status_code == 422  # at most 400 days
    r = await client.get(base, params={"from": "2024-02-01", "to": "2024-01-01"}, headers=headers)
    assert r.status_code == 422
    today = datetime.now(UTC).date()
    default = (await client.get(base, headers=headers)).json()
    assert default["currency"] == "USD" and default["latest"]["rateDate"] == today.isoformat()
    # Outsiders get the usual 404.
    r = await client.get(base, headers=await login())
    assert r.status_code == 404


async def test_cur_ac3_etag_changes_with_the_viewer_currency(client: AsyncClient, login) -> None:
    """A conditional GET must not answer 304 with the other currency's figures."""
    headers = await login()
    tenant = await create_tenant(client, headers)
    url = f"/v1/tenants/{tenant['id']}/costs/forecast"
    first = await client.get(url, headers=headers)
    assert first.status_code == 200
    etag = first.headers["etag"]
    again = await client.get(url, headers={**headers, "If-None-Match": etag})
    assert again.status_code == 304
    await set_currency(client, headers, "NGN")
    after = await client.get(url, headers={**headers, "If-None-Match": etag})
    assert after.status_code == 200
    assert after.headers["etag"] != etag
