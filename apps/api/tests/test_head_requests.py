"""A HEAD request has no side effect (HEAD-AUDIT).

FastAPI 0.170.0 (PR #17052, 28 Dec 2026) answers a HEAD request to any GET route by running
the GET handler and sending no body; before, it answered 405. A HEAD is "identical to GET except
that the server MUST NOT send content" (RFC 9110 §9.3.2): it shows nothing, so nothing a person
would see should follow from it. So a HEAD:

- writes no "viewed" or "listed" audit row for staff reads, joins no workspace (``/v1/me``),
  settles no connect invite, queues no price fetch and makes no Google Cloud service account;
- answers with the status and headers a GET would; when a skipped side effect would have changed
  the GET's body, without ``Content-Length`` (RFC 9110 §8.6: a HEAD response "MUST NOT" carry one
  that differs from the GET's), and without it on the staff reads.

What still happens on a HEAD, on purpose, is listed in ``platform/head.py``. The guard sends a
HEAD to every GET route in the app, before any GET, and checks from outside the app that no
table gained, lost or changed a row, no email went out and no call left the app.
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from botocore.client import BaseClient
from conftest import ADMIN_URL, _with_db
from fake_aws import FakeSessionFactory, healthy_clients
from fake_gcp import FakeGcp
from fake_gcp import install as install_gcp
from fake_gcp import uninstall as uninstall_gcp
from fake_jira import CLOUD_ID as JIRA_SITE
from fake_jira import FakeAtlassian
from fastapi.routing import iter_route_contexts
from httpx import AsyncClient, Response
from psycopg import sql
from sqlalchemy.engine import make_url
from test_access_connect import account, callback_body, link_params
from test_analytics import staff_email  # noqa: F401 - pytest fixture
from test_arch_routes import QUIET, on, recommend, tier_bill
from test_arch_routes import answer as map_answer
from test_arch_routes import path as moves_path
from test_connect_invites import admin_email, link_token, opened, send
from test_costmap_cost_routes import WEB1, member_group
from test_costmap_cost_routes import workspace as map_workspace
from test_data_deletion import workspace as plain_workspace
from test_deploy_build_requests import ask
from test_deploy_routes_read import app_with_report, web_workload
from test_design_partners import add as add_partner
from test_gcp import create_body, gcp
from test_identity import create_tenant
from test_invites import Outbox
from test_jira_oauth import connect_ready as jira_ready
from test_jira_oauth import jira
from test_location import ACCOUNT, LOS, _cost, _queue, _reset_prices, clock, location_on
from test_location import workspace as location_workspace
from test_profile_job import DAY1, clear, cw

from cloudoptics.connectors import service as connectors
from cloudoptics.costmap import arch_jobs
from cloudoptics.costmap import jobs as costmap_jobs
from cloudoptics.notifications.email import set_mailer
from cloudoptics.platform.settings import get_settings

__all__ = ["clock", "cw", "gcp", "jira", "location_on"]  # fixtures, used by name

REVIEWS = "/v1/admin/costmap/reviews"
BUILD_REQUESTS = "/v1/admin/costmap/build-requests"
PARTNERS = "/v1/admin/partners"
INVITE = "/v1/connect-invite"
AUDIT_COUNT = "SELECT count(*) FROM audit_log"


@pytest.fixture
def outbox() -> Iterator[Outbox]:
    box = Outbox()
    set_mailer(box)
    yield box
    set_mailer(None)


def audit_rows(owner_sql, action: str | None = None) -> int:  # type: ignore[no-untyped-def]
    if action is None:
        [(n,)] = owner_sql(AUDIT_COUNT)
    else:
        [(n,)] = owner_sql("SELECT count(*) FROM audit_log WHERE action = %s", action)
    return int(n)


def like_get(head: Response, get: Response, *, length: bool = True) -> None:
    """The HEAD answered as the GET did, without a body; ``length``: with the GET body's
    length, else with no ``Content-Length`` at all (a skipped side effect could change it)."""
    assert head.status_code == get.status_code, (head.status_code, get.status_code)
    assert head.content == b""
    assert head.headers.get("content-type") == get.headers.get("content-type")
    if length:
        assert head.headers.get("content-length") == str(len(get.content))
    else:
        assert "content-length" not in head.headers


# --- the staff reads that are audited ------------------------------------------------------


async def test_a_staff_head_writes_no_viewed_or_listed_row(  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """partner.viewed, costmap.review_viewed and costmap.build_request_viewed (and the three
    lists' rows) mean a person opened the page: a HEAD opens nothing, and carries no length."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        r = await ask(client, w.headers, w.tenant, group, web_workload(plan), "ecs_fargate/x86_64")
        assert r.status_code == 201, r.text
        request_id = r.json()["id"]
        staff = await login(staff_email, mfa=True)
        owner_sql("DELETE FROM design_partner WHERE tenant_id = %s", w.tenant)
        await add_partner(client, staff, w.tenant)
        [(review_id,)] = owner_sql("SELECT id FROM map_review WHERE group_id = %s", group)
        reads = {
            REVIEWS: "costmap.reviews_listed",
            f"{REVIEWS}/{review_id}": "costmap.review_viewed",
            BUILD_REQUESTS: "costmap.build_requests_listed",
            f"{BUILD_REQUESTS}/{request_id}": "costmap.build_request_viewed",
            PARTNERS: "partner.listed",
            f"{PARTNERS}/{w.tenant}": "partner.viewed",
        }
        for url, action in reads.items():
            before = audit_rows(owner_sql)
            head = await client.head(url, headers=staff)
            assert audit_rows(owner_sql) == before, url
            get = await client.get(url, headers=staff)
            assert get.status_code == 200, (url, get.text)
            # The GET still records the view, in the workspace's chain (and the platform's).
            assert audit_rows(owner_sql, action) >= 1, url
            # No body length either: a staff HEAD shows whether the record exists, as the staff
            # lists do, and not how big the customer's record is.
            like_get(head, get, length=False)
    finally:
        clear(owner_sql, w)


# --- /v1/me joins the workspaces the person was invited to -------------------------------


async def test_a_head_of_me_joins_no_workspace(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox
) -> None:
    admin = await login()
    tenant = await create_tenant(client, admin, name="Head Ledger")
    email = f"guest-{uuid.uuid4().hex[:6]}@example.com"
    r = await client.post(
        f"/v1/tenants/{tenant['id']}/invites",
        json={"email": email, "role": "viewer"},
        headers=admin,
    )
    assert r.status_code == 201, r.text
    guest = await login(email)
    joined = "SELECT count(*) FROM audit_log WHERE tenant_id = %s AND action = 'member.joined'"
    head = await client.head("/v1/me", headers=guest)
    assert owner_sql(joined, tenant["id"]) == [(0,)]
    assert owner_sql("SELECT accepted_at FROM invite WHERE tenant_id = %s", tenant["id"]) == [
        (None,)
    ]
    get = await client.get("/v1/me", headers=guest)
    assert [m["tenantId"] for m in get.json()["memberships"]] == [tenant["id"]]
    assert owner_sql(joined, tenant["id"]) == [(1,)]
    # The GET joined, so its body lists one more workspace than a GET in the HEAD's place
    # would have: the HEAD carries no Content-Length to contradict it.
    like_get(head, get, length=False)


# --- connect invites settle when they are read --------------------------------------------


async def test_a_head_settles_no_connect_invite(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox
) -> None:
    """The list settles each invite (connected, or expired: audited and emailed once). A HEAD
    leaves that to the next GET or the 15-minute sweep."""
    tenant, owner = await plain_workspace(client, login, "Head Invites Ltd")
    to = admin_email()
    invite = (await send(client, tenant, owner, to, "azure")).json()
    owner_sql(
        "UPDATE connect_invite SET expires_at = now() - interval '1 minute' WHERE id = %s",
        invite["id"],
    )
    url = f"/v1/tenants/{tenant}/connect-invites"
    expired = "SELECT expiry_notified_at FROM connect_invite WHERE id = %s"
    head = await client.head(url, headers=owner)
    assert owner_sql(expired, invite["id"]) == [(None,)]
    assert [e for e in outbox.sent if e.tag == "connect-invite-expired"] == []
    get = await client.get(url, headers=owner)
    assert owner_sql(expired, invite["id"]) != [(None,)]
    assert [e.tag for e in outbox.sent].count("connect-invite-expired") == 1
    assert get.json()[0]["status"] == "expired"
    like_get(head, get, length=False)


async def test_a_head_in_the_invite_session_marks_nothing_connected(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, outbox: Outbox, quick_create, fake_aws
) -> None:
    acct = account()
    tenant, owner = await plain_workspace(client, login, "Head Hand-off Ltd")
    to = admin_email()
    invite = (await send(client, tenant, owner, to, "aws")).json()
    session, _ = await opened(client, outbox, to)
    setup = (await client.post(f"{INVITE}/session/aws/link", headers=session)).json()
    params = link_params(setup["quickCreateUrl"])
    fake_aws.clients = healthy_clients(acct)
    r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
    assert r.status_code == 200, r.text
    connected = "SELECT connected_at FROM connect_invite WHERE id = %s"
    link = f"{INVITE}/session/aws/link/{setup['intent']['id']}"
    heads = {}
    for url in (link, f"{INVITE}/session"):
        heads[url] = await client.head(url, headers=session)
        assert owner_sql(connected, invite["id"]) == [(None,)], url
        assert not [e for e in outbox.sent if e.tag == "connect-invite-connected"], url
    # The link's status is the link's, which settling does not change: the same length.
    like_get(heads[link], await client.get(link, headers=session))
    view = await client.get(f"{INVITE}/session", headers=session)
    assert view.json()["status"] == "connected"
    assert owner_sql(connected, invite["id"]) != [(None,)]
    # The session view says connected after the GET settled it: the HEAD's length would not.
    like_get(heads[f"{INVITE}/session"], view, length=False)
    assert link_token(outbox, to)  # the original link email is still the one sent


# --- price fetches queued by a read -------------------------------------------------------


async def test_a_head_of_the_moves_queues_no_price_fetch(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch
) -> None:
    w = await map_workspace(client, login, owner_sql, "three_tier", tier_bill())
    gid = member_group(owner_sql, w, WEB1)
    on(monkeypatch, w.tenant)
    map_answer(owner_sql, w, gid, QUIET)
    recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    queued: list[str] = []

    async def capture(payload: str) -> None:
        queued.append(payload)

    monkeypatch.setattr(get_settings(), "jobs_mode", "queue")
    monkeypatch.setattr(arch_jobs, "defer_prices", capture)
    head = await client.head(moves_path(w, gid), headers=w.headers)
    await costmap_jobs.settle()
    assert queued == []
    get = await client.get(moves_path(w, gid), headers=w.headers)
    await costmap_jobs.settle()
    assert get.json()["pricesPending"] is True and len(queued) == 1
    # Queuing changes nothing in the answer: the HEAD keeps the GET's length.
    like_get(head, get)


async def test_a_head_of_the_region_planner_queues_no_price_fetch(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, location_on, clock, monkeypatch
) -> None:
    _reset_prices(owner_sql)
    tenant, headers, connection = await location_workspace(client, login, owner_sql)
    _cost(owner_sql, tenant, connection, date(2026, 12, 20), ACCOUNT, "AmazonEC2", LOS,
          "LOS1-BoxUsage:t3.medium", "44.928", qty="720", listed="44.928")  # fmt: skip
    queued = _queue(monkeypatch)
    url = f"/v1/tenants/{tenant}/location/planner"
    head = await client.head(url, headers=headers)
    assert queued == []
    get = await client.get(url, headers=headers)
    assert get.json()["prices"]["status"] == "asked" and len(queued) == 1
    like_get(head, get, length=False)


# --- Google Cloud (Phase 7, off by default) ----------------------------------------------


async def test_a_head_of_the_google_cloud_setup_makes_no_account(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, gcp
) -> None:
    tenant, headers = await plain_workspace(client, login)
    uninstall_gcp()
    try:
        r = await client.post(
            f"/v1/tenants/{tenant}/connections/gcp", json=create_body(gcp), headers=headers
        )
        assert r.status_code == 201 and r.json()["serviceAccount"] == ""
        conn = r.json()["connection"]["id"]
    finally:
        install_gcp(gcp)
    made = (
        "SELECT count(*) FROM audit_log WHERE tenant_id = %s "
        "AND action = 'gcp.service_account_created'"
    )
    url = f"/v1/tenants/{tenant}/connections/gcp/{conn}"
    head = await client.head(url, headers=headers)
    assert owner_sql(made, tenant) == [(0,)]
    get = await client.get(url, headers=headers)
    assert get.json()["serviceAccount"] and owner_sql(made, tenant) == [(1,)]
    like_get(head, get, length=False)


# --- the guard: every GET route, sent a HEAD, writes nothing --------------------------------

#: Every table of the database, with its row count and how many of its rows a transaction newer
#: than ``since`` wrote (inserted or updated: PostgreSQL gives a new row version the writing
#: transaction's id as ``xmin``). A delete shows in the count.
TABLES = (
    "SELECT table_schema, table_name FROM information_schema.tables "
    "WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema') "
    "AND left(table_schema, 3) <> 'pg_' ORDER BY 1, 2"
)
ONE_TABLE = sql.SQL(
    "SELECT {name}, count(*), count(*) FILTER (WHERE xmin::text::bigint > %(since)s) FROM {table}"
)
#: A transaction id from now on (32 bits, as ``xmin``): anything written later is newer.
NOW_XID = "SELECT mod(pg_current_xact_id()::text::bigint, 4294967296)"


class Tables:
    """The database seen from outside the app, as the superuser (no row-level security)."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self.conn = conn
        names = conn.execute(TABLES).fetchall()
        self.query = sql.SQL(" UNION ALL ").join(
            ONE_TABLE.format(name=sql.Literal(f"{s}.{t}"), table=sql.Identifier(s, t))
            for s, t in names
        )
        self.count = len(names)

    def mark(self) -> tuple[int, dict[str, tuple[int, int]]]:
        [(since,)] = self.conn.execute(NOW_XID).fetchall()
        return int(since), self.rows(int(since))

    def rows(self, since: int) -> dict[str, tuple[int, int]]:
        found = self.conn.execute(self.query, {"since": since}).fetchall()
        return {str(name): (int(n), int(written)) for name, n, written in found}

    def changed(self, mark: tuple[int, dict[str, tuple[int, int]]]) -> dict[str, Any]:
        since, before = mark
        after = self.rows(since)
        return {t: (before[t], after[t]) for t in after if after[t] != before[t]}


@pytest.fixture
def tables(database: dict[str, str]) -> Iterator[Tables]:
    conn = psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True)
    yield Tables(conn)
    conn.close()


def get_routes(app: Any) -> list[str]:
    """Every GET route's path, the app's own and FastAPI's documentation pages alike."""
    routes = iter_route_contexts(app.routes)
    return sorted({str(r.path) for r in routes if "GET" in (r.methods or ())})


#: GET routes kept out of the published API, and why: the guard counts them in by name.
UNPUBLISHED: dict[str, str] = {
    "/v1/azure/consent": "where Microsoft sends an admin back after consenting: a page, not API",
}


def every_get(app: Any) -> list[str]:
    """Every GET route counted apart from the router: the GET operations the API publishes,
    FastAPI's own pages and ``UNPUBLISHED``. The sweep walks ``get_routes`` and must reach
    each of these."""
    published = {p for p, ops in app.openapi()["paths"].items() if "get" in ops}
    docs = (app.openapi_url, app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url)
    return sorted(published | {str(u) for u in docs if u} | set(UNPUBLISHED))


#: The one table a HEAD writes on purpose (``platform/head.py``): the rate limits count it, as a
#: HEAD runs the whole handler. The guard runs with the limits on and checks they counted.
KEPT = "public.rate_limit_counter"

#: The only routes whose HEAD may call out of the app, and why (``platform/head.py``): to Jira
#: (``JIRA_HOSTS``) through ``httpx``, and nowhere else.
JIRA_HOSTS = ("api.atlassian.com", "auth.atlassian.com")
KEPT_CALLS: dict[str, str] = {
    "/v1/tenants/{tenant_id}/integrations/jira/projects": (
        "lists the Jira site's projects: the answer (200, 409 reconnect, 502) is Jira's"),
    "/v1/tenants/{tenant_id}/integrations/jira/projects/{project_id}/issue-types": (
        "lists a project's issue types, the same way"),
}  # fmt: skip

#: Routes the guard's world cannot take far, and why. Each still gets its HEAD, and must answer
#: exactly this status (the test fails when one starts answering 2xx, so the entry goes).
NOT_REACHED: dict[str, tuple[int, str]] = {
    f"{INVITE}/session/azure": (
        403, "no Azure invite: Azure is Phase 7 and its fake needs a certificate and consent; "
             "the read decrypts the connection's code and reads only"),
    "/v1/tenants/{tenant_id}/providers/azure/connections/{connection_id}": (
        404, "no Azure connection (as above); the same read"),
}  # fmt: skip

#: The GET routes that skip a change for a HEAD (``platform/head.py``).
SKIPPING = (
    REVIEWS,
    f"{REVIEWS}/{{review_id}}",
    BUILD_REQUESTS,
    f"{BUILD_REQUESTS}/{{request_id}}",
    PARTNERS,
    f"{PARTNERS}/{{workspace_id}}",
    "/v1/me",
    "/v1/tenants/{tenant_id}/connect-invites",
    f"{INVITE}/session",
    f"{INVITE}/session/aws/link/{{intent_id}}",
    f"{INVITE}/session/gcp",
    "/v1/tenants/{tenant_id}/connections/gcp/{connection_id}",
    "/v1/tenants/{tenant_id}/map/applications/{group_id}/architecture-moves",
    "/v1/tenants/{tenant_id}/location/planner",
)


class Outside:
    """Every call the app makes out of itself. Named by what made it: HTTP through ``httpx``
    (Jira, Google, Stripe, Paystack, Postmark, WorkOS, DigitalOcean: every plug-in and every
    fake's transport goes through ``send``), the AWS SDK in our own account, and a role assumed
    in a customer's account (the session factory, which the AWS fakes stand in for). And under
    them, once ``watch`` starts, every connection a socket opens, whatever opens it (``urllib``,
    ``smtplib``, another SDK), except to the test database."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def http(self, request: httpx.Request) -> None:
        if request.url.host != "test":  # the test client's own requests to the app
            self.calls.append(f"{request.method} {request.url.host}{request.url.path}")

    def watch(self, monkeypatch: pytest.MonkeyPatch, factory: Any, database: str) -> None:
        """From now on, count the roles ``factory`` assumes in customers' accounts, and every
        socket connection but those to ``database``'s host and port."""
        assume = factory.assume

        def counted(role_arn: str, *args: Any, **kwargs: Any) -> Any:
            self.calls.append(f"aws assume {role_arn}")
            return assume(role_arn, *args, **kwargs)

        monkeypatch.setattr(factory, "assume", counted)
        db = make_url(database)
        host, port = db.host or "localhost", db.port or 5432
        allowed = {(host, port)} | {(a[4][0], port) for a in socket.getaddrinfo(host, port)}

        def seen(address: Any) -> None:
            where = tuple(address[:2]) if isinstance(address, tuple) else address
            if where not in allowed:
                shown = f"{where[0]}:{where[1]}" if isinstance(where, tuple) else where
                self.calls.append(f"connect {shown}")

        connect, connect_ex = socket.socket.connect, socket.socket.connect_ex

        def connecting(sock: socket.socket, address: Any) -> None:
            seen(address)
            connect(sock, address)

        def connecting_ex(sock: socket.socket, address: Any) -> int:
            seen(address)
            return connect_ex(sock, address)

        monkeypatch.setattr(socket.socket, "connect", connecting)
        monkeypatch.setattr(socket.socket, "connect_ex", connecting_ex)
        # asyncio's connections too: a selector loop (psycopg's async driver needs one) opens
        # them with ``socket.connect``. Another loop (Windows' proactor) would go unseen.
        assert isinstance(asyncio.get_running_loop(), asyncio.SelectorEventLoop)


@pytest.fixture
def outside(monkeypatch: pytest.MonkeyPatch) -> Outside:
    seen = Outside()
    send_async, send_sync = httpx.AsyncClient.send, httpx.Client.send
    api_call = BaseClient._make_api_call

    async def sending_async(client: Any, request: httpx.Request, *args: Any, **kw: Any) -> Any:
        seen.http(request)
        return await send_async(client, request, *args, **kw)

    def sending_sync(client: Any, request: httpx.Request, *args: Any, **kw: Any) -> Any:
        seen.http(request)
        return send_sync(client, request, *args, **kw)

    def calling_aws(client: Any, operation: str, params: Any) -> Any:
        seen.calls.append(f"aws {client.meta.service_model.service_name} {operation}")
        return api_call(client, operation, params)

    monkeypatch.setattr(httpx.AsyncClient, "send", sending_async)
    monkeypatch.setattr(httpx.Client, "send", sending_sync)
    monkeypatch.setattr(BaseClient, "_make_api_call", calling_aws)
    return seen


@dataclass
class World:
    """One workspace with every feature on and a row behind every path parameter the routes
    take; its admin, a staff member with MFA, and a connect-invite session (AWS)."""

    ids: dict[str, str]
    #: Values for one route family: path prefix -> parameters that differ there.
    overrides: dict[str, dict[str, str]]
    query: dict[str, dict[str, str]]
    member: dict[str, str]
    staff: dict[str, str]
    invite: dict[str, str]
    #: Who asks on a few routes: another cloud's invite session on that cloud's own page, and
    #: on ``/v1/me`` someone invited to the workspace.
    sessions: dict[str, dict[str, str]]

    def url(self, path: str, **values: str) -> str:
        """``path`` with its parameters filled (``values`` first)."""
        ids = dict(self.ids)
        for prefix, found in self.overrides.items():
            if path.startswith(prefix):
                ids.update(found)
        ids.update(values)
        url = path
        for name, value in ids.items():
            url = url.replace("{" + name + "}", value)
        assert "{" not in url, f"no value for a path parameter of {path}"
        return url

    def request(self, path: str) -> tuple[str, str, dict[str, str]]:
        """The URL, its query, and who asks."""
        url = self.url(path)
        query = "&".join(f"{k}={v}" for k, v in self.query.get(path, {}).items())
        if path in self.sessions:
            return url, query, self.sessions[path]
        if path.startswith("/v1/admin/"):
            return url, query, self.staff
        if path.startswith(INVITE):
            return url, query, self.invite
        return url, query, self.member


async def world(  # type: ignore[no-untyped-def]
    client: AsyncClient, login, owner_sql, monkeypatch, staff_address: str, outbox: Outbox,
    atlassian: FakeAtlassian, google_cloud: FakeGcp, w: Any, group: str, plan: Any,
) -> World:  # fmt: skip
    settings = get_settings()
    on(monkeypatch, w.tenant)  # the architecture moves
    workload = web_workload(plan)
    r = await ask(client, w.headers, w.tenant, group, workload, "ecs_fargate/x86_64")
    assert r.status_code == 201, r.text
    request_id = r.json()["id"]
    staff = await login(staff_address, mfa=True)
    owner_sql("DELETE FROM design_partner WHERE tenant_id = %s", w.tenant)
    await add_partner(client, staff, w.tenant)
    [(review,)] = owner_sql("SELECT id FROM map_review WHERE group_id = %s", group)
    rec = recommend(owner_sql, w, "R6_graviton", "i-0a3tweb00000000001", "30.37", "24.29")
    budget, anomaly = str(uuid.uuid4()), str(uuid.uuid4())
    owner_sql(
        "INSERT INTO budget (id, tenant_id, name, scope, amount, currency, thresholds, "
        "recipients) VALUES (%s, %s, 'Monthly', '{}', 100, 'USD', '[]', '{}')",
        budget,
        w.tenant,
    )
    owner_sql(
        "INSERT INTO anomaly (id, tenant_id, usage_date, provider_account_id, service_code, "
        "service_name, actual_usd, expected_usd, mad_usd, impact_usd, engine_version) "
        "VALUES (%s, %s, %s, '111111111111', 'AmazonEC2', 'EC2', 10, 1, 1, 9, 'test')",
        anomaly,
        w.tenant,
        DAY1.date(),
    )
    r = await client.post(f"/v1/tenants/{w.tenant}/exports", json={"kind": "budgets"},
                          headers=w.headers)  # fmt: skip
    assert r.status_code in (201, 202), r.text
    export = r.json()["id"]
    r = await client.post(f"/v1/tenants/{w.tenant}/connections/intents", headers=w.headers)
    assert r.status_code == 201, r.text
    intent = r.json()["intent"]["id"]
    to = admin_email()
    assert (await send(client, w.tenant, w.headers, to, "aws")).status_code == 201
    session, _ = await opened(client, outbox, to)
    r = await client.post(f"{INVITE}/session/aws/link", headers=session)
    assert r.status_code == 201, r.text
    invite_intent = r.json()["intent"]["id"]
    # Its stack reported back, so the invite's own pages would mark it connected (audited,
    # emailed once). The callback checks the new role through the AWS fakes.
    acct, params = account(), link_params(r.json()["quickCreateUrl"])
    aws = connectors.get_session_factory()
    connectors.set_session_factory(FakeSessionFactory(healthy_clients(acct)))
    try:
        r = await client.post("/v1/cfn/callback", json=callback_body(params, acct))
        assert r.status_code == 200, r.text
        await costmap_jobs.settle()
    finally:
        connectors.set_session_factory(aws)
    sessions = {}
    for cloud in ("gcp", "digitalocean"):
        to = admin_email()
        assert (await send(client, w.tenant, w.headers, to, cloud)).status_code == 201
        sessions[cloud], _ = await opened(client, outbox, to)
    # More changes a read makes once, so a HEAD that makes one shows. The Google Cloud
    # connection is made through its invite while Google Cloud is off here: its setup page
    # makes the service account.
    uninstall_gcp()
    try:
        body = create_body(google_cloud)
        r = await client.post(f"{INVITE}/session/gcp", json=body, headers=sessions["gcp"])
    finally:
        install_gcp(google_cloud)
    assert r.status_code == 201 and r.json()["serviceAccount"] == "", r.text
    google = r.json()["connection"]["id"]
    # An expired connect invite: the list settles it (audited and emailed once).
    late = await send(client, w.tenant, w.headers, admin_email(), "azure")
    assert late.status_code == 201, late.text
    owner_sql(
        "UPDATE connect_invite SET expires_at = now() - interval '1 minute' WHERE id = %s",
        late.json()["id"],
    )
    # Someone invited to the workspace who has not been in since: reading who they are joins.
    # Signed in once before, so the sweep's HEAD is not their first sign-in (which writes their
    # user row and the signup event, on purpose: platform/head.py).
    guest_email = f"guest-{uuid.uuid4().hex[:6]}@example.com"
    guest = await login(guest_email)
    assert (await client.get("/v1/me", headers=guest)).status_code == 200
    r = await client.post(f"/v1/tenants/{w.tenant}/invites", headers=w.headers,
                          json={"email": guest_email, "role": "viewer"})  # fmt: skip
    assert r.status_code == 201, r.text
    await jira_ready(client, w.tenant, w.headers, atlassian)
    # The bills' last full week and month, for the pages that need a week of bills.
    [(last,)] = owner_sql("SELECT max(usage_date) FROM cost_daily WHERE tenant_id = %s", w.tenant)
    monday = last - timedelta(days=last.weekday() + 7)
    ids = {
        "tenant_id": w.tenant,
        "workspace_id": w.tenant,
        "connection_id": w.connection,
        "group_id": group,
        "workload_id": workload,
        "option_id": "lambda_event",  # listed; the recommended one waits for its review
        "review_id": str(review),
        "request_id": request_id,
        "recommendation_id": rec,
        "budget_id": budget,
        "anomaly_id": anomaly,
        "export_id": export,
        "intent_id": intent,
        "month": f"{last:%Y-%m}",
        "project_id": "10000",
    }
    overrides = {
        INVITE: {"intent_id": invite_intent},
        "/v1/tenants/{tenant_id}/connections/gcp/": {"connection_id": google},
    }
    jira_base = "/v1/tenants/{tenant_id}/integrations/jira/projects"
    query = {
        "/v1/fx/rates": {"currency": "NGN"},
        jira_base: {"site": JIRA_SITE},
        f"{jira_base}/{{project_id}}/issue-types": {"site": JIRA_SITE},
        "/v1/tenants/{tenant_id}/digest/preview": {"week": monday.isoformat()},
        "/v1/tenants/{tenant_id}/review": {"today": (monday + timedelta(days=7)).isoformat()},
    }
    # Every switch on, last: billing's plan limits would refuse the connections above.
    for name in (
        "data_location",
        "billing_enabled",
        "weekly_review",
        "spike_warning",
        "guardrail_check",
        "costmap_split_offer",
        "fx_stale_alerts",
    ):
        monkeypatch.setattr(settings, name, True)
    # The rate limits on, as in production, high enough for the sweep.
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    for name in ("user", "tenant", "public", "callback", "site"):
        monkeypatch.setattr(settings, f"rate_limit_{name}_per_minute", 1_000_000)
    # From here every job is queued, so a job a read queues is a row the guard sees.
    monkeypatch.setattr(settings, "jobs_mode", "queue")
    by_path = {
        "/v1/me": guest,
        f"{INVITE}/session/gcp": sessions["gcp"],
        f"{INVITE}/session/digitalocean/oauth": sessions["digitalocean"],
    }
    return World(ids, overrides, query, w.headers, staff, session, by_path)


async def test_a_head_to_any_get_route_writes_nothing(  # type: ignore[no-untyped-def]
    app,
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    gcp,
    jira,
    quick_create,
    outbox: Outbox,
    tables: Tables,
    outside: Outside,
    database: dict[str, str],
    staff_email: str,  # noqa: F811
) -> None:
    """Every GET route in the app, sent a HEAD by someone allowed to read it: no table gains,
    loses or changes a row, no email goes and no call leaves the app, and the status is the one
    a GET gets. Every HEAD goes first: a GET may use up a state the world holds (an expired
    invite, an account not made yet), which would hide a later route's HEAD acting on it. Every
    route must answer 2xx in this world, except those in ``NOT_REACHED``."""
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wd = await world(
            client, login, owner_sql, monkeypatch, staff_email, outbox, jira, gcp, w, group, plan
        )
        outside.watch(monkeypatch, connectors.get_session_factory(), database["app"])
        assert tables.count > 90
        paths = get_routes(app)
        every = every_get(app)  # the same routes, counted another way
        assert len(every) > 100 and set(every) <= set(paths)
        written: dict[str, Any] = {}
        counted: list[str] = []
        called: list[str] = []
        heads: dict[str, int] = {}
        for path in paths:
            url, query, headers = wd.request(path)
            mark, emails, calls = tables.mark(), len(outbox.sent), len(outside.calls)
            head = await client.head(url, params=query, headers=headers)
            await costmap_jobs.settle()  # what the request left to run after its commit
            heads[path] = head.status_code
            changed = tables.changed(mark)
            if changed.pop(KEPT, None):
                counted.append(path)
            if len(outbox.sent) > emails:
                changed["emails"] = [e.tag for e in outbox.sent[emails:]]
            if made := outside.calls[calls:]:
                if path in KEPT_CALLS:  # Jira only: any other call still counts
                    called.append(path)
                    made = [c for c in made if c.split()[1].split("/")[0] not in JIRA_HOSTS]
                if made:
                    changed["calls"] = made
            if changed:
                written[path] = changed
        assert sorted(heads) == every  # every GET route was sent its HEAD
        # Then every GET, for the status each HEAD must have matched.
        answered: dict[str, tuple[int, int]] = {}
        for path in paths:
            url, query, headers = wd.request(path)
            get = await client.get(url, params=query, headers=headers)
            await costmap_jobs.settle()
            answered[path] = (heads[path], get.status_code)
    finally:
        clear(owner_sql, w)
    assert written == {}
    # The rate limits were on, and counted the HEADs (the one write kept on purpose); the Jira
    # lists did call Jira (the calls kept on purpose), so neither allowance is stale.
    assert len(counted) > 90
    assert sorted(called) == sorted(KEPT_CALLS)
    # Every GET route got the status its HEAD got.
    assert sorted(answered) == every
    assert {p: s for p, s in answered.items() if s[0] != s[1]} == {}
    # Not a vacuous sweep: every route but the listed few answered 2xx, so its handler ran.
    short = {p: s[0] for p, s in answered.items() if not 200 <= s[0] < 300}
    assert short == {p: status for p, (status, _) in NOT_REACHED.items()}


async def test_a_head_is_refused_as_a_get_is(  # type: ignore[no-untyped-def]
    app,
    client: AsyncClient,
    login,
    owner_sql,
    monkeypatch,
    cw,
    gcp,
    jira,
    quick_create,
    outbox: Outbox,
    staff_email: str,  # noqa: F811
) -> None:
    """A route that skips a change for a HEAD still runs every check before it: for an id that
    doesn't exist, for an id that exists but is someone else's or another route's, and for
    someone who may not read the page, its HEAD gets the status its GET gets (a HEAD that
    returned early would answer 200)."""
    assert set(SKIPPING) <= set(get_routes(app))
    w, group, _, plan = await app_with_report(client, login, owner_sql, monkeypatch)
    try:
        wd = await world(
            client, login, owner_sql, monkeypatch, staff_email, outbox, jira, gcp, w, group, plan
        )
        stranger = await login(f"stranger-{uuid.uuid4().hex[:6]}@example.com")  # not staff
        statuses: dict[str, tuple[int, int]] = {}
        for path in SKIPPING:
            url, query, _ = wd.request(path)
            # Someone who may not read it: no sign-in for /v1/me, a made-up invite session on
            # the invite's pages, else a signed-in person of no workspace and not staff.
            if path == "/v1/me":
                outsider: dict[str, str] = {}
            elif path.startswith(INVITE):
                outsider = {"Authorization": "ConnectInvite not-a-session"}
            else:
                outsider = stranger
            tries = {f"outsider {path}": (url, outsider)}
            # An id that doesn't exist, in the path's last parameter.
            names = [part[1:-1] for part in path.split("/") if part.startswith("{")]
            if names:
                _, _, asker = wd.request(path)
                unknown = wd.url(path, **{names[-1]: str(uuid.uuid4())})
                tries[f"unknown {path}"] = (unknown, asker)
            for label, (target, headers) in tries.items():
                head = await client.head(target, params=query, headers=headers)
                get = await client.get(target, params=query, headers=headers)
                statuses[label] = (head.status_code, get.status_code)
        # An id that exists but is not this asker's or this route's: the checks these handlers
        # make themselves, after their dependencies (which run for a HEAD whatever it does).
        link = f"{INVITE}/session/aws/link/{{intent_id}}"
        google = "/v1/tenants/{tenant_id}/connections/gcp/{connection_id}"
        others = {
            # The workspace's own AWS link, not the one this invite made.
            f"someone else's {link}": (
                wd.url(link, intent_id=wd.ids["intent_id"]), wd.invite, 404),
            # Another cloud's invite, on the AWS link and on the Google Cloud page.
            f"other cloud {link}": (wd.url(link), wd.sessions[f"{INVITE}/session/gcp"], 403),
            f"other cloud {INVITE}/session/gcp": (
                wd.url(f"{INVITE}/session/gcp"), wd.invite, 403),
            # The workspace's AWS connection, on the Google Cloud page.
            f"other kind {google}": (
                wd.url(google, connection_id=wd.ids["connection_id"]), wd.member, 404),
        }  # fmt: skip
        for label, (target, headers, _) in others.items():
            head = await client.head(target, headers=headers)
            get = await client.get(target, headers=headers)
            statuses[label] = (head.status_code, get.status_code)
    finally:
        clear(owner_sql, w)
    assert len(statuses) == len(SKIPPING) + 8 + len(others)
    assert {k: s for k, s in statuses.items() if s[0] != s[1] or s[0] < 400} == {}
    assert {k: statuses[k] for k in others} == {k: (s, s) for k, (_, _, s) in others.items()}
