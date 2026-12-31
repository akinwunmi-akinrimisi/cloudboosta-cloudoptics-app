"""The Free plan's one cloud account on every create path (PRD v2 4a, PRD section 7; PR #228
review round 1, S8: mutant M6 survived). Google Cloud, Azure and DigitalOcean create their
connections through their own routes, and each can reconnect a disconnected account; every one
of them counts against the limit, and a reconnect is a new account in use."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from fake_azure import FakeAzure
from fake_digitalocean import FakeDigitalOcean
from fake_gcp import FakeGcp
from httpx import AsyncClient
from test_azure import azure, body  # noqa: F401 - fixture
from test_data_deletion import account_id, workspace
from test_digitalocean import _connect as do_connect
from test_digitalocean import fake_do  # noqa: F401 - fixture
from test_gcp import create_body, gcp  # noqa: F401 - fixture

from cloudoptics.platform.settings import get_settings

Sql = Callable[..., list[tuple[Any, ...]]]

pytestmark = pytest.mark.usefixtures("database")


@pytest.fixture(autouse=True)
def billing_on(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "billing_enabled", True)
    monkeypatch.setattr(s, "billing_catalogue_json", "")
    monkeypatch.setattr(s, "billing_design_partners", "")


async def aws(client: AsyncClient, tenant: str, headers: dict) -> Any:
    return await client.post(
        f"/v1/tenants/{tenant}/connections", json={"awsAccountId": account_id()}, headers=headers
    )


def refused(r: Any) -> bool:
    return (r.status_code, r.json().get("code")) == (403, "plan_limit")


async def disconnect(client: AsyncClient, tenant: str, headers: dict, conn: str) -> None:
    r = await client.delete(f"/v1/tenants/{tenant}/connections/{conn}", headers=headers)
    assert r.status_code == 204, r.text


def status_of(owner_sql: Sql, conn: str) -> str:
    return str(owner_sql("SELECT status FROM cloud_connection WHERE id = %s", conn)[0][0])


async def test_free_counts_a_google_cloud_account_and_its_reconnect(
    client: AsyncClient,
    login: Any,
    owner_sql: Sql,
    gcp: FakeGcp,  # noqa: F811
) -> None:
    tenant, headers = await workspace(client, login, "Gcp Free Ltd")
    url = f"/v1/tenants/{tenant}/connections/gcp"
    r = await client.post(url, json=create_body(gcp), headers=headers)
    assert r.status_code == 201, r.text
    conn = r.json()["connection"]["id"]
    assert refused(await aws(client, tenant, headers))
    await disconnect(client, tenant, headers, conn)
    assert (await aws(client, tenant, headers)).status_code == 201
    r = await client.post(url, json=create_body(gcp), headers=headers)
    assert refused(r), r.text
    assert status_of(owner_sql, conn) == "disconnected"


async def test_free_counts_an_azure_subscription_and_its_reconnect(
    client: AsyncClient,
    login: Any,
    owner_sql: Sql,
    azure: FakeAzure,  # noqa: F811
) -> None:
    tenant, headers = await workspace(client, login, "Azure Free Ltd")
    url = f"/v1/tenants/{tenant}/providers/azure/connections"
    r = await client.post(url, json=body(azure.subscription), headers=headers)
    assert r.status_code == 201, r.text
    conn = r.json()["connection"]["id"]
    assert refused(await aws(client, tenant, headers))
    await disconnect(client, tenant, headers, conn)
    assert (await aws(client, tenant, headers)).status_code == 201
    r = await client.post(url, json=body(azure.subscription), headers=headers)
    assert refused(r), r.text
    assert status_of(owner_sql, conn) == "disconnected"


async def test_free_counts_a_digitalocean_team_and_its_reconnect(
    client: AsyncClient,
    login: Any,
    owner_sql: Sql,
    fake_do: FakeDigitalOcean,  # noqa: F811
) -> None:
    tenant, headers = await workspace(client, login, "Do Free Ltd")
    token = fake_do.add_token()
    r = await do_connect(client, tenant, headers, token)
    assert r.status_code == 201, r.text
    conn = r.json()["id"]
    assert refused(await aws(client, tenant, headers))
    await disconnect(client, tenant, headers, conn)
    assert (await aws(client, tenant, headers)).status_code == 201
    r = await do_connect(client, tenant, headers, token)
    assert refused(r), r.text
    assert status_of(owner_sql, conn) == "disconnected"
    # A second team, never connected before, is refused too.
    assert refused(await do_connect(client, tenant, headers, fake_do.add_token()))


async def test_five_aws_creates_at_once_on_free_make_one_connection(
    client: AsyncClient, login: Any, owner_sql: Sql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 2 (the verifier's scenario; mutant N20 survived): five AWS creates at once
    on a Free workspace, each held between the count and its commit (at the audit write). The
    per-workspace lock makes them count one after the other: one 201, four 403 plan_limit."""
    from cloudoptics.audit import log as audit_log

    tenant, headers = await workspace(client, login, "Race Free Ltd")
    real = audit_log.record

    async def held(session: Any, **kwargs: Any) -> Any:
        if kwargs.get("action") == "connection.created":
            await asyncio.sleep(0.3)  # keeps the transaction open while the others count
        return await real(session, **kwargs)

    monkeypatch.setattr(audit_log, "record", held)
    answers = await asyncio.gather(*(aws(client, tenant, headers) for _ in range(5)))
    codes = sorted(
        (r.status_code, r.json().get("code") if r.status_code != 201 else None) for r in answers
    )
    assert codes == [(201, None)] + [(403, "plan_limit")] * 4, codes
    rows = owner_sql(
        "SELECT count(*) FROM cloud_connection WHERE tenant_id = %s AND status <> 'disconnected'",
        tenant,
    )
    assert rows[0][0] == 1
