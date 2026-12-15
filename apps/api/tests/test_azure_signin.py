"""Connect Azure by signing in (ADR-020) against the fake Azure: the sign-in state and the
session (tampering, replay, expiry, another user or workspace), the plan, apply (idempotent
re-runs, a partial failure, missing rights with a plain message), a subscription another
workspace reads, EA and MCA billing accounts, and that the delegated token is nowhere: not in
a log line, a response, or the database once apply has started."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from fake_azure import DIRECTORY, FakeAzure, install
from httpx import AsyncClient, Response
from test_data_deletion import member, workspace

from cloudoptics.platform.settings import get_settings
from cloudoptics.providers.azure import signin

Sql = Callable[..., list[tuple[Any, ...]]]
REPO = Path(__file__).resolve().parents[3]
SUBSCRIPTION_STEPS = [
    "role_reader",
    "role_cost_reader",
    "provider",
    "resource_group",
    "storage",
    "container",
    "role_blob_reader",
    "tag",
    "export",
    "run",
]


@pytest.fixture
def azure() -> Iterator[FakeAzure]:
    fake, undo = install()
    fake.redirect_uri = get_settings().azure_signin_callback_url
    yield fake
    undo()


def parse(url: str) -> tuple[str, dict[str, str]]:
    parts = urlsplit(url)
    return parts.path, dict(parse_qsl(parts.query))


def _base(tenant: str) -> str:
    return f"/v1/tenants/{tenant}/providers/azure/signin"


async def _start(client: AsyncClient, tenant: str, headers: dict[str, str]) -> dict[str, str]:
    r = await client.post(f"{_base(tenant)}/start", headers=headers)
    assert r.status_code == 201, r.text
    path, query = parse(r.json()["authorizeUrl"])
    assert path == "/organizations/oauth2/v2.0/authorize"
    return query


async def _back(
    client: AsyncClient, tenant: str, headers: dict[str, str], fake: FakeAzure
) -> dict[str, str]:
    """Start, then the user signs in and approves at Microsoft."""
    _, back = parse(fake.authorize(await _start(client, tenant, headers)))
    return back


async def _callback(
    client: AsyncClient, tenant: str, headers: dict[str, str], back: dict[str, str]
) -> Response:
    return await client.post(
        f"{_base(tenant)}/callback",
        json={"code": back["code"], "state": back["state"]},
        headers=headers,
    )


async def _signed_in(
    client: AsyncClient, tenant: str, headers: dict[str, str], fake: FakeAzure
) -> dict[str, Any]:
    r = await _callback(client, tenant, headers, await _back(client, tenant, headers, fake))
    assert r.status_code == 201, r.text
    return dict(r.json())


async def _plan(
    client: AsyncClient, tenant: str, headers: dict[str, str], session: str, sub: str, **extra: Any
) -> Response:
    return await client.post(
        f"{_base(tenant)}/plan",
        json={"session": session, "subscriptionId": sub, **extra},
        headers=headers,
    )


async def _apply(
    client: AsyncClient, tenant: str, headers: dict[str, str], session: str
) -> Response:
    return await client.post(f"{_base(tenant)}/apply", json={"session": session}, headers=headers)


async def _connect(
    client: AsyncClient, tenant: str, headers: dict[str, str], fake: FakeAzure
) -> dict[str, Any]:
    """The whole sign-in: back from Microsoft, pick the subscription, plan, apply."""
    scopes = await _signed_in(client, tenant, headers, fake)
    r = await _plan(client, tenant, headers, scopes["session"], fake.subscription)
    assert r.status_code == 200, r.text
    r = await _apply(client, tenant, headers, scopes["session"])
    assert r.status_code == 200, r.text
    return dict(r.json())


# --- pure parts ---------------------------------------------------------------------------


def test_claims_names_and_the_export_body() -> None:
    assert signin.claims("not-a-jwt") == {}
    assert signin.claims("a.b.c") == {}
    token = signin.UserToken("x" * 40, datetime.now(UTC), DIRECTORY)
    assert "x" * 40 not in repr(token)
    a = signin.assignment_name("/subscriptions/S", signin.READER, "p")
    assert a == signin.assignment_name("/SUBSCRIPTIONS/s", signin.READER, "p")
    assert a != signin.assignment_name("/subscriptions/s", signin.COST_MANAGEMENT_READER, "p")
    name = signin.storage_name(signin.uuid.uuid4(), "1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d")
    assert len(name) == 24 and name.isalnum() and name == name.lower()
    plan = signin.Plan("subscription", "s", None, None, "westeurope", "p", "rg", name)
    now = datetime(2026, 11, 20, 15, tzinfo=UTC)
    props = signin.export_body(plan, now)["properties"]
    assert props["definition"] == {
        "type": "FocusCost",
        "timeframe": "MonthToDate",
        "dataSet": {"granularity": "Daily", "configuration": {"dataVersion": "1.0r2"}},
    }
    assert props["format"] == "Parquet" and props["partitionData"] is True
    assert props["schedule"]["recurrence"] == "Daily"
    assert props["schedule"]["recurrencePeriod"]["from"] == "2026-11-21T00:00:00Z"
    assert props["deliveryInfo"]["destination"]["resourceId"] == plan.storage_id
    assert signin.deploy_url().startswith(
        "https://portal.azure.com/#create/Microsoft.Template/uri/https%3A%2F%2F"
    )


def test_the_deploy_to_azure_template_creates_the_same_things() -> None:
    template = json.loads((REPO / "infra/azure/cloudoptics-access.json").read_text("utf-8"))
    assert template["$schema"].endswith("/subscriptionDeploymentTemplate.json#")
    assert "principalId" in template["parameters"]
    text = json.dumps(template)
    for needed in (
        "Microsoft.Resources/resourceGroups",
        "Microsoft.Storage/storageAccounts",
        "blobServices/containers",
        "Microsoft.CostManagement/exports",
        "FocusCost",
        "Microsoft.Authorization/roleAssignments",
        signin.READER,
        signin.COST_MANAGEMENT_READER,
        signin.STORAGE_BLOB_DATA_READER,
        "cloudoptics-verify",
    ):
        assert needed in text, needed
    assert text.count('"principalType": "ServicePrincipal"') == 3
    assert '"allowBlobPublicAccess": false' in text
    assert '"supportsHttpsTrafficOnly": true' in text


# --- configuration ------------------------------------------------------------------------


async def test_hidden_until_the_app_is_configured(client: AsyncClient, login: Any) -> None:
    tenant, headers = await workspace(client, login)
    r = await client.get(_base(tenant), headers=headers)
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert r.json()["deployUrl"].startswith("https://portal.azure.com/#create/")
    r = await client.post(f"{_base(tenant)}/start", headers=headers)
    assert r.status_code == 404 and r.json()["code"] == "signin_not_configured"


async def test_only_admins_sign_in(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login)
    assert (await client.get(_base(tenant), headers=headers)).json()["enabled"] is True
    viewer = await member(client, login, owner_sql, tenant, "member")
    assert (await client.post(f"{_base(tenant)}/start", headers=viewer)).status_code == 403


# --- the journey --------------------------------------------------------------------------


async def test_sign_in_plans_creates_and_costs_load(
    client: AsyncClient,
    login: Any,
    owner_sql: Sql,
    azure: FakeAzure,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    tenant, headers = await workspace(client, login, "Signed In Azure Ltd")
    query = await _start(client, tenant, headers)
    settings = get_settings()
    # The documented authorization request: one delegated scope, no offline_access.
    assert query["client_id"] == settings.azure_client_id
    assert query["scope"] == "https://management.azure.com/user_impersonation"
    assert "offline_access" not in query["scope"] and "openid" not in query["scope"]
    assert query["prompt"] == "consent" and query["response_mode"] == "query"
    assert query["redirect_uri"] == settings.azure_signin_callback_url
    assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 43
    _, back = parse(azure.authorize(query))
    texts: list[str] = []
    r = await _callback(client, tenant, headers, back)
    assert r.status_code == 201, r.text
    texts.append(r.text)
    scopes = r.json()
    assert scopes["directoryId"] == DIRECTORY
    assert [s["id"] for s in scopes["subscriptions"]] == [azure.subscription]
    session = scopes["session"]
    # The token waits only encrypted, in the 15-minute session row.
    token = azure.user_tokens[-1]
    rows = owner_sql(
        "SELECT token_enc, expires_at - now() FROM oauth_state WHERE tenant_id = %s "
        "AND token_enc IS NOT NULL",
        tenant,
    )
    assert len(rows) == 1 and token.encode() not in bytes(rows[0][0])
    assert timedelta(minutes=14) < rows[0][1] <= timedelta(minutes=15)

    r = await _plan(client, tenant, headers, session, azure.subscription)
    assert r.status_code == 200, r.text
    texts.append(r.text)
    plan = r.json()
    assert [s["id"] for s in plan["steps"]] == SUBSCRIPTION_STEPS
    assert plan["principalId"] == azure.sp_object_id
    assert plan["scope"] == f"/subscriptions/{azure.subscription}"
    assert "Owner" in plan["needs"] and plan["deployUrl"]
    assert azure.writes == []  # The plan changes nothing.

    r = await _apply(client, tenant, headers, session)
    assert r.status_code == 200, r.text
    texts.append(r.text)
    applied = r.json()
    assert applied["status"] == "done", applied
    assert [s["status"] for s in applied["steps"]] == ["done"] * len(SUBSCRIPTION_STEPS)
    cid = applied["connection"]["id"]
    assert applied["connection"]["storageAccount"] == plan["storageAccount"]
    progress = await client.post(
        f"{_base(tenant)}/progress", json={"session": session}, headers=headers
    )
    texts.append(progress.text)
    assert [s["status"] for s in progress.json()["steps"]] == ["done"] * len(SUBSCRIPTION_STEPS)
    # The documented calls, as the user: role assignments with principalType, idempotent PUTs.
    puts = [w for w in azure.writes if "roleAssignments" in w]
    assert len(puts) == 3 and all("api-version=2022-04-01" in w for w in puts)
    assert any(w.startswith("POST") and w.endswith("/run?api-version=2026-06-01")
               for w in azure.writes)  # fmt: skip
    store = azure.storage[plan["storageAccount"]]
    code = store.tags["cloudoptics-verify"]
    assert code.startswith("co-")
    assert (f"/subscriptions/{azure.subscription}", "Reader") in azure.roles
    # The session is spent and holds no token any more.
    assert owner_sql(
        "SELECT count(*) FROM oauth_state WHERE tenant_id = %s AND token_enc IS NOT NULL", tenant
    ) == [(0,)]
    log = owner_sql("SELECT setup_log FROM azure_connection WHERE connection_id = %s", cid)[0][0]
    assert [e["id"] for e in log] == SUBSCRIPTION_STEPS
    audit = owner_sql(
        "SELECT after FROM audit_log WHERE tenant_id = %s AND action = 'connection.created'",
        tenant,
    )[0][0]
    assert audit["method"] == "sign_in" and len(audit["created"]) == len(SUBSCRIPTION_STEPS)

    # Check access: the app's own credential reads it; ownership by the tag set for us.
    r = await client.post(
        f"/v1/tenants/{tenant}/providers/azure/connections/{cid}/validate", headers=headers
    )
    assert r.status_code == 200, r.text
    texts.append(r.text)
    checks = {c["id"]: c["status"] for c in r.json()["permissionChecks"]}
    assert r.json()["status"] == "healthy", checks
    assert checks["ownership"] == "ok" and checks["export_data"] == "ok"
    months = owner_sql(
        "SELECT count(DISTINCT billing_period) FROM cost_daily WHERE connection_id = %s", cid
    )[0][0]
    assert months == 2

    # The delegated token: in no response, log line or row.
    everything = owner_sql(
        "SELECT coalesce(string_agg(t::text, ''), '') FROM (SELECT row_to_json(a) t FROM "
        "audit_log a WHERE tenant_id = %s UNION ALL SELECT row_to_json(s) FROM sync_run s "
        "WHERE tenant_id = %s UNION ALL SELECT row_to_json(c) FROM cloud_connection c "
        "WHERE tenant_id = %s UNION ALL SELECT row_to_json(z) FROM azure_connection z "
        "WHERE tenant_id = %s UNION ALL SELECT row_to_json(o) FROM oauth_state o "
        "WHERE tenant_id = %s) x",
        tenant, tenant, tenant, tenant, tenant,
    )[0][0]  # fmt: skip
    texts += [
        (await client.get(f"/v1/tenants/{tenant}/connections{p}", headers=headers)).text
        for p in ("", f"/{cid}")
    ]
    for part in (token, token.split(".")[1], back["code"]):
        assert part not in everything
        assert part not in caplog.text
        assert all(part not in t for t in texts)


async def test_state_tampering_replay_expiry_and_other_users(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login, "State Ltd")
    back = await _back(client, tenant, headers, azure)
    tampered = {
        **back,
        "state": back["state"][:-2] + ("AA" if back["state"][-2:] != "AA" else "BB"),
    }
    r = await _callback(client, tenant, headers, tampered)
    assert r.status_code == 400 and r.json()["code"] == "signin_state"
    # The same admin in another workspace, and another admin of this one: not theirs.
    other = (
        await client.post(
            "/v1/tenants", json={"name": "Other", "countryCode": "NG"}, headers=headers
        )
    ).json()["id"]
    assert (await _callback(client, other, headers, back)).json()["code"] == "signin_state"
    colleague = await member(client, login, owner_sql, tenant, "admin")
    assert (await _callback(client, tenant, colleague, back)).json()["code"] == "signin_state"
    r = await _callback(client, tenant, headers, back)
    assert r.status_code == 201, r.text
    # Replay.
    r = await _callback(client, tenant, headers, back)
    assert r.status_code == 400 and r.json()["code"] == "signin_state"
    # Expired after 10 minutes.
    late = await _back(client, tenant, headers, azure)
    owner_sql(
        "UPDATE oauth_state SET expires_at = now() - interval '1 second' WHERE tenant_id = %s "
        "AND used_at IS NULL AND token_enc IS NULL",
        tenant,
    )
    assert (await _callback(client, tenant, headers, late)).json()["code"] == "signin_state"
    # A wrong code spends the state: no second try with it.
    bad = await _back(client, tenant, headers, azure)
    r = await _callback(client, tenant, headers, {**bad, "code": "0.Anot-the-code"})
    assert r.status_code == 422 and r.json()["code"] == "signin_refused"
    assert (await _callback(client, tenant, headers, bad)).json()["code"] == "signin_state"


async def test_the_session_is_single_use_bound_and_short(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login, "Session Ltd")
    session = (await _signed_in(client, tenant, headers, azure))["session"]
    # Apply needs a plan first.
    assert (await _apply(client, tenant, headers, session)).json()["code"] == "signin_session"
    colleague = await member(client, login, owner_sql, tenant, "admin")
    r = await _plan(client, tenant, colleague, session, azure.subscription)
    assert r.status_code == 400 and r.json()["code"] == "signin_session"
    stranger, stranger_headers = await workspace(client, login, "Stranger Ltd")
    r = await _plan(client, stranger, stranger_headers, session, azure.subscription)
    assert r.status_code == 400
    # A subscription the sign-in can't see is refused, whatever the browser sends.
    r = await _plan(client, tenant, headers, session, "00000000-0000-4000-8000-000000000000")
    assert r.status_code == 422 and r.json()["code"] == "signin_scope"
    assert (await _plan(client, tenant, headers, session, azure.subscription)).status_code == 200
    assert (await _apply(client, tenant, headers, session)).json()["status"] == "done"
    r = await _apply(client, tenant, headers, session)
    assert r.status_code == 400 and r.json()["code"] == "signin_session"
    # Expired: the purge wipes the token at once, in every workspace.
    late = (await _signed_in(client, tenant, headers, azure))["session"]
    owner_sql(
        "UPDATE oauth_state SET expires_at = now() - interval '1 second' WHERE tenant_id = %s "
        "AND token_enc IS NOT NULL",
        tenant,
    )
    assert await signin.purge_all() >= 1
    assert owner_sql(
        "SELECT count(*) FROM oauth_state WHERE token_enc IS NOT NULL AND tenant_id = %s", tenant
    ) == [(0,)]
    r = await _plan(client, tenant, headers, late, azure.subscription)
    assert r.status_code == 400 and r.json()["code"] == "signin_session"


async def test_applying_again_is_safe_and_reuses_everything(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login, "Twice Ltd")
    first = await _connect(client, tenant, headers, azure)
    second = await _connect(client, tenant, headers, azure)
    assert second["status"] == "done", second
    assert second["connection"]["id"] == first["connection"]["id"]
    results = {s["id"]: s["result"] for s in second["steps"]}
    assert (
        results["role_reader"] == "already there" and results["resource_group"] == "already there"
    )
    assert results["export"] == "updated"
    assert len(azure.assignments) == 3 and len(azure.storage) == 1
    assert len(azure.exports[f"/subscriptions/{azure.subscription}"]) == 1
    codes = owner_sql(
        "SELECT count(*) FROM cloud_connection WHERE tenant_id = %s AND provider = 'azure'", tenant
    )
    assert codes == [(1,)]
    # The same ownership code: the tag did not change.
    tag = next(iter(azure.storage.values())).tags["cloudoptics-verify"]
    cid = first["connection"]["id"]
    r = await client.get(f"/v1/tenants/{tenant}/providers/azure/connections/{cid}", headers=headers)
    assert r.json()["ownershipCode"] == tag


async def test_a_failed_step_stops_and_a_new_sign_in_finishes(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login, "Partial Ltd")
    azure.fail_once.add("/blobservices/default/containers/")
    failed = await _connect(client, tenant, headers, azure)
    assert failed["status"] == "failed" and failed["code"] == "azure_error"
    status = {s["id"]: s["status"] for s in failed["steps"]}
    assert status["storage"] == "done" and status["container"] == "failed"
    assert status["tag"] == "pending" and failed["connection"] is None
    assert "not made twice" in failed["message"]
    assert owner_sql("SELECT count(*) FROM cloud_connection WHERE tenant_id = %s", tenant) == [(0,)]
    done = await _connect(client, tenant, headers, azure)
    assert done["status"] == "done"
    assert len(azure.storage) == 1 and len(azure.assignments) == 3
    assert owner_sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = %s "
        "AND action = 'connection.signin_failed'",
        tenant,
    ) == [(1,)]


async def test_without_rights_to_assign_roles_nothing_is_made(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login, "Contributor Ltd")
    azure.user_rights = {"contributor"}
    failed = await _connect(client, tenant, headers, azure)
    assert failed["status"] == "failed" and failed["code"] == "missing_role_rights"
    assert failed["message"] == (
        "Your account can't assign roles on this subscription. Ask an Owner, or send this to "
        "your admin."
    )
    assert failed["steps"][0]["status"] == "failed"
    assert azure.groups == set() and azure.storage == {} and azure.assignments == {}
    # Contributor plus User Access Administrator is enough.
    azure.user_rights = {"contributor", "uaa"}
    assert (await _connect(client, tenant, headers, azure))["status"] == "done"
    # Reader only: role assignment refused first, again with nothing made in this run.
    other, other_headers = await workspace(client, login, "Reader Ltd")
    azure.user_rights = {"reader"}
    before = len(azure.writes)
    failed = await _connect(client, other, other_headers, azure)
    assert failed["code"] == "missing_role_rights" and len(azure.writes) == before + 1


async def test_a_subscription_another_workspace_reads_is_refused(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    tenant, headers = await workspace(client, login, "First Azure Ltd")
    cid = (await _connect(client, tenant, headers, azure))["connection"]["id"]
    r = await client.post(
        f"/v1/tenants/{tenant}/providers/azure/connections/{cid}/validate", headers=headers
    )
    assert r.json()["status"] == "healthy"
    other, other_headers = await workspace(client, login, "Second Azure Ltd")
    session = (await _signed_in(client, other, other_headers, azure))["session"]
    r = await _plan(client, other, other_headers, session, azure.subscription)
    assert r.status_code == 409 and r.json()["code"] == "account_in_use"
    assert "another Cloudoptics workspace" in r.json()["title"]
    # The first workspace itself may run it again.
    assert (await _connect(client, tenant, headers, azure))["status"] == "done"


async def test_billing_accounts_ea_mca_and_unsupported(
    client: AsyncClient, login: Any, owner_sql: Sql, azure: FakeAzure
) -> None:
    def account(name: str, agreement: str) -> dict[str, Any]:
        return {"name": name, "id": f"/providers/Microsoft.Billing/billingAccounts/{name}",
                "properties": {"agreementType": agreement, "displayName": name}}  # fmt: skip

    mca = "aaaaaaaa-0000-0000-0000-000000000000:bbbbbbbb-0000-0000-0000-000000000000_2019-05-31"
    azure.user_billing = [
        account("7898901", "EnterpriseAgreement"),
        account(mca, "MicrosoftCustomerAgreement"),
        account("20000000-0000-0000-0000-000000000001", "MicrosoftOnlineServicesProgram"),
    ]
    tenant, headers = await workspace(client, login, "Enrollment Ltd")
    scopes = await _signed_in(client, tenant, headers, azure)
    assert [b["supported"] for b in scopes["billingAccounts"]] == [True, True, False]
    session = scopes["session"]
    mosp = "20000000-0000-0000-0000-000000000001"
    r = await _plan(client, tenant, headers, session, azure.subscription,
                    scopeType="billing_account", billingAccountId=mosp)  # fmt: skip
    assert r.status_code == 422 and r.json()["code"] == "signin_agreement"
    r = await _plan(client, tenant, headers, session, azure.subscription,
                    scopeType="billing_account", billingAccountId="7898901")  # fmt: skip
    assert r.status_code == 200, r.text
    steps = [s["id"] for s in r.json()["steps"]]
    assert steps[0] == "role_billing" and "role_cost_reader" not in steps
    assert r.json()["scope"] == "/providers/Microsoft.Billing/billingAccounts/7898901"
    applied = (await _apply(client, tenant, headers, session)).json()
    assert applied["status"] == "done", applied
    assert any("/billingAccounts/7898901/billingRoleAssignments/" in w and w.startswith("PUT")
               and "api-version=2024-04-01" in w for w in azure.writes)  # fmt: skip
    assert applied["connection"]["scopeType"] == "billing_account"

    # MCA: the createBillingRoleAssignment action; without the billing owner role, a plain no.
    azure.user_billing_rights = False
    other, other_headers = await workspace(client, login, "Customer Agreement Ltd")
    session = (await _signed_in(client, other, other_headers, azure))["session"]
    r = await _plan(client, other, other_headers, session, azure.subscription,
                    scopeType="billing_account", billingAccountId=mca)  # fmt: skip
    assert r.status_code == 200, r.text
    failed = (await _apply(client, other, other_headers, session)).json()
    assert (
        failed["code"] == "missing_billing_rights" and "billing account owner" in failed["message"]
    )
    assert any(w.startswith("POST") and "createBillingRoleAssignment" in w for w in azure.writes)
