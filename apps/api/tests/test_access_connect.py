"""Connecting with the single stack: one-click link, the stack's callback, moving over."""

from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fake_aws import client_error, healthy_clients
from httpx import AsyncClient
from test_connections import workspace

from cloudoptics.connectors import aws
from cloudoptics.platform.settings import Settings, get_settings


def account() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(12))


def link_params(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    return {k: v[0] for k, v in parse_qs(parsed.fragment.split("?", 1)[1]).items()}


def callback_body(params: dict[str, str], account: str, **extra: Any) -> dict[str, Any]:
    return {
        "requestType": "Create",
        "ref": params["param_ConnectionRef"],
        "tenantId": params["param_TenantId"],
        "externalId": params["param_ExternalId"],
        "accountId": account,
        "management": True,
        "curBucket": f"cloudoptics-cur-{account}",
        "curPrefix": "cloudoptics",
        "stackName": "cloudoptics-access",
        "templateVersion": aws.ACCESS_TEMPLATE_VERSION,
        **extra,
    }


async def new_link(
    client: AsyncClient,
    tenant: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    r = await client.post(f"/v1/tenants/{tenant}/connections/intents", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def test_one_click_link_needs_no_account_id(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    tenant, headers = await workspace(client, login)
    setup = await new_link(client, tenant, headers)
    assert setup["intent"]["status"] == "waiting"
    params = link_params(setup["quickCreateUrl"])
    assert params["stackName"] == "cloudoptics-access"
    assert params["templateURL"].endswith("/cloudoptics-access.yaml")
    assert params["param_CallbackUrl"].endswith("/api/v1/cfn/callback")
    assert params["param_ConnectionRef"] == f"i:{setup['intent']['id']}"
    assert params["param_TenantId"] == tenant
    assert len(params["param_ExternalId"]) >= 32


async def test_the_stack_reports_its_account_and_the_connection_is_checked(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    setup = await new_link(client, tenant, headers)
    params = link_params(setup["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)

    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    assert r.status_code == 200, r.text
    connection_id = r.json()["connectionId"]

    intent = await client.get(
        f"/v1/tenants/{tenant}/connections/intents/{setup['intent']['id']}", headers=headers
    )
    assert intent.json() == {
        "id": setup["intent"]["id"],
        "status": "connected",
        "connectionId": connection_id,
        "error": None,
        "expiresAt": setup["intent"]["expiresAt"],
    }
    conn = (await client.get(f"/v1/tenants/{tenant}/connections", headers=headers)).json()
    [c] = conn
    assert c["awsAccountId"] == acct
    assert c["accountType"] == "management"
    assert c["stackName"] == "cloudoptics-access"
    assert c["stackVersion"] == aws.ACCESS_TEMPLATE_VERSION
    assert c["status"] == "healthy"  # validated straight away (inline jobs in tests)
    assert fake_aws.calls[-1][0] == f"arn:aws:iam::{acct}:role/CloudopticsBillingReader"

    # The setup step may call again (an update): same connection, no duplicate.
    again = await client.post(
        "/v1/cfn/callback", json=callback_body(params, acct, requestType="Update")
    )
    assert again.json()["connectionId"] == connection_id
    assert len((await client.get(f"/v1/tenants/{tenant}/connections", headers=headers)).json()) == 1


async def test_a_wrong_external_id_is_refused(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct, externalId="y" * 43))
    assert r.status_code == 404
    other_tenant, _ = await workspace(client, login)
    r = await client.post(
        "/v1/cfn/callback", json=callback_body(params, acct, tenantId=other_tenant)
    )
    assert r.status_code == 404


async def test_an_account_already_connected_is_explained_on_the_waiting_page(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    first = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    assert (
        await client.post("/v1/cfn/callback", json=callback_body(first, acct))
    ).status_code == 200

    second = await new_link(client, tenant, headers)
    r = await client.post(
        "/v1/cfn/callback", json=callback_body(link_params(second["quickCreateUrl"]), acct)
    )
    assert r.status_code == 409
    assert "already connected" in r.json()["title"]
    intent = await client.get(
        f"/v1/tenants/{tenant}/connections/intents/{second['intent']['id']}", headers=headers
    )
    assert intent.json()["status"] == "waiting"
    assert "already connected" in intent.json()["error"]


async def test_an_existing_connection_moves_to_the_single_stack_and_keeps_its_id(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    created = await client.post(
        f"/v1/tenants/{tenant}/connections",
        json={"awsAccountId": acct, "accountType": "management"},
        headers=headers,
    )
    connection_id = created.json()["connection"]["id"]
    assert created.json()["updateAvailable"] is True
    move = link_params(created.json()["accessQuickCreateUrl"])
    assert move["param_ConnectionRef"] == f"c:{connection_id}"
    assert move["param_ExternalId"] == created.json()["externalId"]  # same trust, same history

    fake_aws.clients = healthy_clients(acct)
    wrong = await client.post("/v1/cfn/callback", json=callback_body(move, "999988887777"))
    assert wrong.status_code == 409
    assert f"Sign in to {acct}" in wrong.json()["title"]

    r = await client.post("/v1/cfn/callback", json=callback_body(move, acct))
    assert r.json()["connectionId"] == connection_id
    setup = await client.get(
        f"/v1/tenants/{tenant}/connections/{connection_id}/setup", headers=headers
    )
    assert setup.json()["connection"]["stackName"] == "cloudoptics-access"
    assert setup.json()["updateAvailable"] is False

    log = await client.get(f"/v1/tenants/{tenant}/audit-log", headers=headers)
    assert "connection.stack_changed" in [e["action"] for e in log.json()["entries"]]


async def test_the_220_update_is_optional_for_a_210_stack(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, quick_create, fake_aws, owner_sql, monkeypatch
) -> None:
    """Founder (16 Dec 2026): 2.2.0 only adds AWS split cost data, so a 2.1.0 stack is told the
    update is optional and what it is for; older stacks still need it.

    Review of #148: until the split data offer is on (owner test T11, and the 2.2.0 template
    published), a 2.1.0 stack is told nothing: the Update button would apply the hosted copy,
    still 2.1.0, and the banner would never clear."""
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    connection_id = r.json()["connectionId"]

    async def setup() -> dict[str, Any]:
        got = await client.get(
            f"/v1/tenants/{tenant}/connections/{connection_id}/setup", headers=headers
        )
        return got.json()  # type: ignore[no-any-return]

    latest = await setup()
    assert (latest["updateAvailable"], latest["updateOptional"], latest["updateNote"]) == (
        False,
        False,
        None,
    )
    version = "UPDATE cloud_connection SET stack_version = %s WHERE id = %s"
    owner_sql(version, "2.1.0", connection_id)
    hidden = await setup()
    assert (hidden["updateAvailable"], hidden["updateOptional"], hidden["updateNote"]) == (
        False,
        False,
        None,
    )
    monkeypatch.setattr(get_settings(), "costmap_split_offer", True)
    older = await setup()
    assert older["updateAvailable"] is True and older["updateOptional"] is True
    assert older["updateNote"] == aws.OPTIONAL_UPDATE_NOTE
    assert "optional" in older["updateNote"] and "split cost data" in older["updateNote"]
    owner_sql(version, "2.0.4", connection_id)
    required = await setup()
    assert required["updateAvailable"] is True and required["updateOptional"] is False
    assert required["updateNote"] is None
    monkeypatch.setattr(get_settings(), "costmap_split_offer", False)
    still = await setup()  # a required update is shown whatever the offer
    assert still["updateAvailable"] is True and still["updateOptional"] is False


async def test_the_230_update_is_not_offered_for_split_data(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, quick_create, fake_aws, owner_sql, monkeypatch
) -> None:
    """2.3.0 only adds scaling reads to the optional map role (ADR-024 section 1). A 2.2.0 stack
    already has the split data switch, so the split data offer does not ask it to update: until
    the template is published (owner action O1), Update would apply the hosted 2.2.0 copy and
    the banner would never clear. The test sets the version as it was before O1."""
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    connection_id = r.json()["connectionId"]
    monkeypatch.setattr(get_settings(), "costmap_split_offer", True)
    monkeypatch.setattr(get_settings(), "access_template_published", "2.2.0")  # before O1
    owner_sql("UPDATE cloud_connection SET stack_version = '2.2.0' WHERE id = %s", connection_id)
    got = await client.get(
        f"/v1/tenants/{tenant}/connections/{connection_id}/setup", headers=headers
    )
    body = got.json()
    assert body["latestStackVersion"] == "2.2.0"  # 2.3.0 not yet published (O1)
    assert (body["updateAvailable"], body["updateOptional"], body["updateNote"]) == (
        False,
        False,
        None,
    )


async def test_only_the_published_template_version_is_shown(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, quick_create, fake_aws, owner_sql, monkeypatch
) -> None:
    """Review I3 of #164: until the owner publishes 2.3.0 (O1) and sets
    CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED, every customer sees 2.2.0 as the latest version and
    is offered nothing that needs 2.3.0. The split data note says what the update adds, and
    mentions the map's scaling reads when the update also brings them. The test replays the
    window before O1 (done 24 Dec 2026) by setting the version back to 2.2.0."""
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    connection_id = r.json()["connectionId"]
    settings = get_settings()
    monkeypatch.setattr(settings, "access_template_published", "2.2.0")  # before O1
    monkeypatch.setattr(settings, "costmap_deploy", True)
    monkeypatch.setattr(settings, "costmap_deploy_workspaces", str(tenant))
    monkeypatch.setattr(settings, "costmap_split_offer", True)
    stack = "UPDATE cloud_connection SET stack_version = %s, map_access = %s WHERE id = %s"

    async def setup(version: str, map_access: str = "on") -> dict[str, Any]:
        owner_sql(stack, version, map_access, connection_id)
        got = await client.get(
            f"/v1/tenants/{tenant}/connections/{connection_id}/setup", headers=headers
        )
        assert got.status_code == 200, got.text
        return got.json()  # type: ignore[no-any-return]

    body = await setup("2.2.0")
    assert body["latestStackVersion"] == "2.2.0"
    assert (body["updateAvailable"], body["updateOptional"], body["updateAddsSplit"]) == (
        False,
        False,
        False,
    )
    body = await setup("2.1.0")
    assert body["latestStackVersion"] == "2.2.0" and body["updateOptional"] is True
    assert body["updateNote"] == aws.OPTIONAL_UPDATE_NOTE and body["updateAddsSplit"] is True
    assert "only need" not in body["updateNote"]

    monkeypatch.setattr(settings, "access_template_published", "2.3.0")  # O1 done
    body = await setup("2.2.0")
    assert body["latestStackVersion"] == "2.3.0" and body["updateOptional"] is True
    assert body["updateNote"] == aws.SCALING_UPDATE_NOTE and body["updateAddsSplit"] is False
    body = await setup("2.1.0")  # both: split data and, the map being on, scaling reads
    assert body["updateNote"] == aws.SPLIT_AND_SCALING_UPDATE_NOTE
    assert body["updateAddsSplit"] is True
    body = await setup("2.1.0", "off")  # no map role: the update adds the split option only
    assert body["updateNote"] == aws.OPTIONAL_UPDATE_NOTE
    with pytest.raises(ValueError, match="access_template_published"):
        Settings(access_template_published="latest")


async def test_deleting_the_stack_disconnects_the_account(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    fake_aws.assume_error = client_error("AccessDenied", "AssumeRole")  # the role is gone
    r = await client.post(
        "/v1/cfn/callback", json=callback_body(params, acct, requestType="Delete")
    )
    assert r.json()["status"] == "disconnected"
    [c] = (await client.get(f"/v1/tenants/{tenant}/connections", headers=headers)).json()
    assert c["status"] == "disconnected"

    # Creating the stack again from the same link does not bring it back: that needs an
    # admin (Reconnect, or a new link, both with a new External ID).
    fake_aws.assume_error = None
    again = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    assert again.status_code == 409
    [c] = (await client.get(f"/v1/tenants/{tenant}/connections", headers=headers)).json()
    assert c["status"] == "disconnected"

    fresh = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    assert fresh["param_ExternalId"] != params["param_ExternalId"]
    r = await client.post("/v1/cfn/callback", json=callback_body(fresh, acct))
    assert r.json()["connectionId"] == c["id"]
    [c] = (await client.get(f"/v1/tenants/{tenant}/connections", headers=headers)).json()
    assert c["status"] == "healthy"


async def test_a_failed_member_rollout_is_in_the_audit_log(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    reason = "failed: ClientError: You must enable organizations access"
    r = await client.post(
        "/v1/cfn/callback", json=callback_body(params, acct, memberRollout=reason)
    )
    assert r.json()["status"] == "accepted"  # billing still connects
    log = (await client.get(f"/v1/tenants/{tenant}/audit-log", headers=headers)).json()
    [entry] = [e for e in log["entries"] if e["action"] == "connection.member_rollout_failed"]
    assert entry["after"]["reason"] == reason


async def test_member_roles_left_behind_by_a_deleted_stack_are_in_the_audit_log(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, headers = await workspace(client, login)
    params = link_params((await new_link(client, tenant, headers))["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    reason = "failed: member roles not removed: RuntimeError: ended FAILED"
    body = callback_body(params, acct, requestType="Delete", memberRollout=reason)
    fake_aws.assume_error = client_error("AccessDenied", "AssumeRole")
    assert (await client.post("/v1/cfn/callback", json=body)).json()["status"] == "disconnected"
    log = (await client.get(f"/v1/tenants/{tenant}/audit-log", headers=headers)).json()
    [entry] = [e for e in log["entries"] if e["action"] == "connection.member_roles_left"]
    assert entry["after"]["reason"] == reason


async def test_the_link_leaves_the_application_map_off_by_default(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    tenant, headers = await workspace(client, login)
    # No body at all (older clients), an empty body, and an explicit false: all the same.
    for body in (None, {}, {"enableMap": False}):
        setup = await new_link(client, tenant, headers, body)
        assert "param_EnableApplicationMap" not in link_params(setup["quickCreateUrl"])


async def test_enable_map_sets_the_stack_parameter_in_the_link(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    tenant, headers = await workspace(client, login)
    setup = await new_link(client, tenant, headers, {"enableMap": True})
    params = link_params(setup["quickCreateUrl"])
    assert params["param_EnableApplicationMap"] == "true"
    # The rest of the link is the same as without the map.
    assert params["param_ConnectionRef"] == f"i:{setup['intent']['id']}"
    assert params["param_TenantId"] == tenant


async def test_enable_map_must_be_a_boolean(
    client: AsyncClient, login, quick_create, fake_aws
) -> None:
    tenant, headers = await workspace(client, login)
    r = await client.post(
        f"/v1/tenants/{tenant}/connections/intents", headers=headers, json={"enableMap": "maybe"}
    )
    assert r.status_code == 422


def test_stack_update_url_opens_the_update_page_with_the_template_chosen() -> None:
    url = aws.stack_update_url("https://bucket.s3.amazonaws.com/cloudoptics-access.yaml")
    assert url.startswith(
        "https://us-east-1.console.aws.amazon.com/cloudformation/home?region=us-east-1"
        "#/stacks/update/template?"
    )
    assert f"stackId={aws.ACCESS_STACK_NAME}" in url
    assert "templateURL=https%3A%2F%2Fbucket.s3.amazonaws.com%2Fcloudoptics-access.yaml" in url


async def test_an_unreadable_rollout_says_why_with_the_stacks_last_failure() -> None:
    import uuid
    from types import SimpleNamespace

    from cloudoptics.connectors.routes import _rollout_problem

    class _Db:
        def __init__(self, reason: str | None) -> None:
            self.reason = reason

        async def execute(self, *_: object) -> SimpleNamespace:
            return SimpleNamespace(scalar_one_or_none=lambda: self.reason)

    t, c = uuid.uuid4(), uuid.uuid4()
    words = await _rollout_problem(_Db("failed: X: boom"), t, c, "StackSetNotFoundException")
    assert words == (
        "AWS has not set up the rollout to member accounts. "
        "The stack's last try said: failed: X: boom"
    )
    assert "(AccessDenied)" in await _rollout_problem(_Db(None), t, c, "AccessDenied")
