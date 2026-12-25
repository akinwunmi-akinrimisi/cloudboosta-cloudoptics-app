"""Every route with ``{tenant_id}`` in its path requires membership of that workspace.

The routes come from the app's own route table, so a new workspace route is covered the
day it is added. Each one must depend on ``require_role`` (ViewerAccess / MemberAccess /
AdminAccess), and a signed-in user who is not a member (they have a workspace of their own)
gets the same 404 as for a workspace that does not exist (multi-cloud plan, Phase 0).
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import Iterator
from typing import Any

from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts
from httpx import AsyncClient

# (method, path) -> why the route may skip the membership check. None today: the CloudFormation
# callback (HMAC-signed, /v1/connections/callback) and the staff routes (/v1/admin/...) carry
# no {tenant_id} in their paths.
EXEMPT: dict[tuple[str, str], str] = {}

SAMPLE = {"month": "2026-10"}

ROLE_RANK = {"viewer": 0, "member": 1, "admin": 2}
# Routes whose minimum role is pinned (a write route is listed here when it lands).
MINIMUM_ROLE: dict[tuple[str, str], str] = {
    # S5b.5 (plan Task 20): "Mark as done" records only, for members and admins.
    ("POST", "/v1/tenants/{tenant_id}/map/applications/{group_id}/moves/{move_id}/done"): "member",
    # S5b.8 (plan Task 27): queuing the report again is for members and admins.
    ("POST", "/v1/tenants/{tenant_id}/map/applications/{group_id}/report/run"): "member",
    # S5b.9 (plan Task 37): the daily drift check's state is for every member, viewers too.
    ("GET", "/v1/tenants/{tenant_id}/map/applications/{group_id}/drift"): "viewer",
    # S5b.8 (plan Task 28): asking Cloudboosta to build an item is for members and admins.
    ("POST", "/v1/tenants/{tenant_id}/map/applications/{group_id}/build-requests"): "member",
    # 5b-MOVES (ADR-023 §9): the architecture moves are read by every member, viewers too.
    ("GET", "/v1/tenants/{tenant_id}/map/applications/{group_id}/architecture-moves"): "viewer",
    # X11: the team day rate is set on the workspace, by an admin.
    ("PATCH", "/v1/tenants/{tenant_id}"): "admin",
    # PRD v2 FXT AC2: the rate the workspace paid is entered (and removed) by an admin.
    ("PUT", "/v1/tenants/{tenant_id}/fx/paid/{month}"): "admin",
    ("DELETE", "/v1/tenants/{tenant_id}/fx/paid/{month}"): "admin",
    # PRD v2 4b-JIRA (ADR-033): an admin connects Jira and picks where issues go; any member
    # creates an issue from a recommendation; everyone sees the state.
    ("GET", "/v1/tenants/{tenant_id}/integrations/jira"): "viewer",
    ("POST", "/v1/tenants/{tenant_id}/integrations/jira/oauth/start"): "admin",
    ("POST", "/v1/tenants/{tenant_id}/integrations/jira/oauth/callback"): "admin",
    ("GET", "/v1/tenants/{tenant_id}/integrations/jira/projects"): "admin",
    ("GET", "/v1/tenants/{tenant_id}/integrations/jira/projects/{project_id}/issue-types"): "admin",
    ("PUT", "/v1/tenants/{tenant_id}/integrations/jira/target"): "admin",
    ("DELETE", "/v1/tenants/{tenant_id}/integrations/jira"): "admin",
    ("GET", "/v1/tenants/{tenant_id}/recommendations/{recommendation_id}/jira-issue"): "viewer",
    ("POST", "/v1/tenants/{tenant_id}/recommendations/{recommendation_id}/jira-issue"): "member",
}


def _calls(dependant: Dependant) -> Iterator[Any]:
    for dep in dependant.dependencies:
        yield dep.call
        yield from _calls(dep)


def _requires_role(dependant: Dependant) -> bool:
    return any(
        getattr(call, "__qualname__", "") == "require_role.<locals>.dependency"
        for call in _calls(dependant)
    )


def _minimum(dependant: Dependant) -> str | None:
    """The highest ``require_role`` minimum among the route's dependencies."""
    found = [
        inspect.getclosurevars(call).nonlocals["minimum"]
        for call in _calls(dependant)
        if getattr(call, "__qualname__", "") == "require_role.<locals>.dependency"
    ]
    return max(found, key=ROLE_RANK.__getitem__) if found else None


def tenant_routes(app) -> list[tuple[str, str, Dependant]]:  # type: ignore[no-untyped-def]
    found = []
    for route in iter_route_contexts(app.routes):
        path = route.path or ""
        if "/tenants/{" not in path and "{tenant_id}" not in path:
            continue
        for method in sorted(route.methods or ()):
            if method != "HEAD":
                found.append((method, path, route.dependant))
    return found


def _fill(path: str, tenant: str) -> str:
    out = path.replace("{tenant_id}", tenant)
    while "{" in out:
        start = out.index("{")
        name = out[start + 1 : out.index("}", start)]
        out = out.replace("{" + name + "}", SAMPLE.get(name, str(uuid.uuid4())), 1)
    return out


def test_the_route_table_is_found(app) -> None:  # type: ignore[no-untyped-def]
    routes = tenant_routes(app)
    assert len(routes) > 60
    # Workspace routes name the workspace {tenant_id}: the access dependency reads that name.
    assert [p for _, p, _ in routes if "/tenants/{" in p and "/tenants/{tenant_id}" not in p] == []
    assert set(EXEMPT) - {(m, p) for m, p, _ in routes} == set(), "stale EXEMPT entry"
    # The dependency check tells routes apart: /v1/me needs a user, not a membership.
    [me] = [r for r in iter_route_contexts(app.routes) if r.path == "/v1/me" and "GET" in r.methods]
    assert not _requires_role(me.dependant)


def test_every_workspace_route_depends_on_require_role(app) -> None:  # type: ignore[no-untyped-def]
    missing = [
        f"{m} {p}"
        for m, p, dependant in tenant_routes(app)
        if (m, p) not in EXEMPT and not _requires_role(dependant)
    ]
    assert missing == [], "use ViewerAccess / MemberAccess / AdminAccess"


def test_pinned_minimum_roles(app) -> None:  # type: ignore[no-untyped-def]
    got = {(m, p): _minimum(d) for m, p, d in tenant_routes(app) if (m, p) in MINIMUM_ROLE}
    assert got == MINIMUM_ROLE


async def test_non_members_get_404_on_every_workspace_route(
    app,  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
) -> None:
    owner = await login()
    r = await client.post(
        "/v1/tenants", json={"name": "Private", "countryCode": "NG"}, headers=owner
    )
    tenant = r.json()["id"]
    outsider = await login()
    r = await client.post(
        "/v1/tenants", json={"name": "Other", "countryCode": "KE"}, headers=outsider
    )
    assert r.status_code == 201

    wrong = []
    for method, path, _ in tenant_routes(app):
        if (method, path) in EXEMPT:
            continue
        for target in (tenant, str(uuid.uuid4())):
            r = await client.request(method, _fill(path, target), headers=outsider, json={})
            if r.status_code != 404:
                wrong.append(f"{method} {path}: {r.status_code}")
    assert wrong == []
    # Nothing was changed by the attempts: the workspace still has its one member and name.
    members = await client.get(f"/v1/tenants/{tenant}/members", headers=owner)
    assert len(members.json()) == 1
    assert (await client.get(f"/v1/tenants/{tenant}", headers=owner)).json()["name"] == "Private"


def test_staff_costmap_routes_need_staff_with_mfa(app) -> None:  # type: ignore[no-untyped-def]
    """The deployment-advice staff routes (/v1/admin/costmap, plan Task 38) carry no
    {tenant_id}: each depends on the staff check (platform admin with MFA) that opens the
    analytics read scope, as the stage 5a exit gate does."""
    found = [
        (method, route.path, route.dependant)
        for route in iter_route_contexts(app.routes)
        if (route.path or "").startswith("/v1/admin/costmap/")
        for method in sorted(route.methods or ())
        if method != "HEAD"
    ]
    assert ("GET", "/v1/admin/costmap/acceptance") in {(m, p) for m, p, _ in found}
    missing = [
        f"{m} {p}"
        for m, p, dependant in found
        if not any(
            getattr(call, "__qualname__", "") == "analytics_staff" for call in _calls(dependant)
        )
    ]
    assert missing == []


def test_staff_partner_routes_need_staff_with_mfa(app) -> None:  # type: ignore[no-untyped-def]
    """The design-partner routes (/v1/admin/partners, PRD v2 stage 3c) name a workspace as
    {workspace_id}, not {tenant_id}: staff are not its members. Each depends on the staff check
    (platform admin with MFA) that ``partners.STAFF_DEPENDENCY`` names: the object the routes
    use. Since SEC-A (#232) that is the shared staff check, ``identity.deps.staff_member``
    (``staff_with_mfa`` before the session is taken); the routes open their own scope."""
    from cloudoptics.analytics import partners
    from cloudoptics.identity import deps

    assert partners.STAFF_DEPENDENCY is deps.staff_member

    found = [
        (method, route.path, route.dependant)
        for route in iter_route_contexts(app.routes)
        if (route.path or "").startswith("/v1/admin/partners")
        for method in sorted(route.methods or ())
        if method != "HEAD"
    ]
    assert {(m, p) for m, p, _ in found} == {
        ("GET", "/v1/admin/partners"),
        ("POST", "/v1/admin/partners"),
        ("GET", "/v1/admin/partners/{workspace_id}"),
        ("DELETE", "/v1/admin/partners/{workspace_id}"),
        ("PUT", "/v1/admin/partners/{workspace_id}/answers/{question}"),
        ("DELETE", "/v1/admin/partners/{workspace_id}/answers/{question}"),
    }
    missing = [
        f"{m} {p}"
        for m, p, dependant in found
        if not any(call is partners.STAFF_DEPENDENCY for call in _calls(dependant))
    ]
    assert missing == []


# --- Staff routes (/v1/admin/...) -----------------------------------------------------------------

#: The staff-console routes the walk below must find (a sanity floor, not the list it checks).
KNOWN_ADMIN_ROUTES = {
    ("GET", "/v1/admin/analytics/funnel"),
    ("GET", "/v1/admin/support-access"),
    ("GET", "/v1/admin/costmap/acceptance"),
    ("POST", "/v1/admin/fx/rates"),
}


def admin_routes(app) -> list[tuple[str, str, Dependant]]:  # type: ignore[no-untyped-def]
    return [
        (method, route.path, route.dependant)
        for route in iter_route_contexts(app.routes)
        if (route.path or "").startswith("/v1/admin/")
        for method in sorted(route.methods or ())
        if method != "HEAD"
    ]


def test_every_admin_route_needs_staff_with_mfa(app) -> None:  # type: ignore[no-untyped-def]
    """Every /v1/admin route depends on ``identity.deps.staff_with_mfa`` (platform admin with a
    verified email, then a multi-factor session: OWASP ASVS 4.0.3, 4.3.1). No exemptions: the
    routes come from the app's own table, so a staff route added later is covered."""
    found = admin_routes(app)
    assert KNOWN_ADMIN_ROUTES - {(m, p) for m, p, _ in found} == set()
    missing = [
        f"{m} {p}"
        for m, p, dependant in found
        if not any(
            getattr(call, "__qualname__", "") == "staff_with_mfa" for call in _calls(dependant)
        )
    ]
    assert missing == []


async def test_staff_without_mfa_are_refused_on_every_admin_route(
    app,  # type: ignore[no-untyped-def]
    client: AsyncClient,
    login,
) -> None:
    """Staff signed in without MFA get ``401 mfa_required`` on every /v1/admin route, and anyone
    who is not staff gets 403, before the route reads its body or parameters."""
    from cloudoptics.platform.settings import get_settings

    staff_email = f"staff-{uuid.uuid4().hex[:8]}@cloudoptics.example"
    settings = get_settings()
    before = settings.platform_admin_emails
    settings.platform_admin_emails = staff_email
    try:
        without_mfa = await login(staff_email)
        customer = await login(mfa=True)
        wrong = []
        for method, path, _ in admin_routes(app):
            url = _fill(path, str(uuid.uuid4()))
            r = await client.request(method, url, headers=without_mfa, json={})
            if r.status_code != 401 or r.json().get("code") != "mfa_required":
                wrong.append(f"{method} {path} (staff without MFA): {r.status_code}")
            r = await client.request(method, url, headers=customer, json={})
            if r.status_code != 403:
                wrong.append(f"{method} {path} (not staff): {r.status_code}")
    finally:
        settings.platform_admin_emails = before
    assert wrong == []
