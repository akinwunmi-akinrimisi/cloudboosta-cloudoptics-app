"""Staff routes check MFA before the request takes a database connection (ADR-029 §8).

``identity.deps.staff_with_mfa`` decides who is staff from the token's claims and, when the
token cannot say whether this session used MFA (WorkOS), asks WorkOS about this session
(``session_used_mfa``, tests/test_staff_session_mfa.py). It takes no database session. Every
route that uses it solves it before ``platform.db.session_dependency``, which takes the
request's connection; FastAPI solves a route's dependencies in the order they are declared,
each one's own first (fastapi ``solve_dependencies``), and the route-table walk below pins that
order for every staff route.

The probe: a fake WorkOS whose session lookup stops until the test lets it go. While it is
stopped, the request pool lends no connection, the app role has no transaction open, and every
request connection can be taken at once. This is a minimal probe of its own; it can switch to
the shared one that PR #221 adds to test_outside_calls.py once that merges.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from test_connection_budget import _api_routes, _solved_in_order

from cloudoptics.identity import auth, deps
from cloudoptics.identity.auth import Claims, ProviderCredentialError, ProviderError
from cloudoptics.platform import db
from cloudoptics.platform.settings import get_settings

Sql = Callable[..., list[tuple[Any, ...]]]
APP_IN_TRANSACTION = (
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
    "AND usename = 'cloudoptics_app' AND xact_start IS NOT NULL"
)
WAIT_S = 15.0  # a stopped lookup gives up after this, so a failing test cannot hang

#: One route of each staff router: the rate desk, analytics and the support console.
ROUTES = [
    ("POST", "/v1/admin/fx/rates", {"currency": "MAD", "rate": "10.2", "confirm": True}, 201),
    ("GET", "/v1/admin/analytics/funnel", None, 200),
    ("GET", "/v1/admin/support-access", None, 200),
]


class StaffWorkOS:
    """A verifier like WorkOS's for one staff member: the token cannot say whether MFA was
    used (``mfa=None``), so the session lookup is asked. ``answer`` is what the lookup returns
    or raises; with ``stop`` set, the lookup waits until the test sets ``go``. The enrolment
    lookup (the workspace MFA policy's) answers ``enrolled``; staff checks never ask it."""

    def __init__(self, email: str, answer: bool | Exception = True, *, stop: bool = False):
        self.email = email
        self.answer = answer
        self.stop = stop
        self.enrolled = True
        self.asked: list[str] = []
        self.sessions_asked: list[tuple[str, str | None]] = []
        self.enrolled_asked: list[str] = []
        self.entered = asyncio.Event()
        self.go = asyncio.Event()

    async def verify(self, token: str) -> Claims:
        return Claims(
            subject=f"workos|{token}",
            email=self.email,
            name="Rates Desk",
            email_verified=True,
            mfa=None,
            session_id=f"sid-{token}",
        )

    async def session_used_mfa(self, subject: str, session_id: str | None) -> bool:
        self.asked.append(subject)
        self.sessions_asked.append((subject, session_id))
        if self.stop:
            self.entered.set()
            await asyncio.wait_for(self.go.wait(), WAIT_S)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def mfa_enrolled(self, subject: str) -> bool:
        self.enrolled_asked.append(subject)
        return self.enrolled


@pytest.fixture
def staff(app, monkeypatch) -> Iterator[Callable[..., StaffWorkOS]]:  # type: ignore[no-untyped-def]
    """Installs a ``StaffWorkOS`` for a fresh staff address on the allowlist."""
    settings = get_settings()
    before = settings.platform_admin_emails

    def install(answer: bool | Exception = True, *, stop: bool = False) -> StaffWorkOS:
        email = f"staff-{uuid.uuid4().hex[:8]}@cloudoptics.example"
        settings.platform_admin_emails = email
        fake = StaffWorkOS(email, answer, stop=stop)
        monkeypatch.setattr(auth, "get_verifier", lambda: fake)
        monkeypatch.setattr(deps, "get_verifier", lambda: fake)
        return fake

    yield install
    settings.platform_admin_emails = before


def bearer() -> dict[str, str]:
    return {"Authorization": f"Bearer user_{uuid.uuid4().hex[:10]}"}


async def every_connection_free(engine: AsyncEngine) -> bool:
    """Another request's view: every request connection can be taken within 2 s (under
    ``db_pool_timeout``), so none is held by the request that is waiting on WorkOS."""
    settings = get_settings()
    held: list[AsyncConnection] = []
    try:
        async with asyncio.timeout(2):
            for _ in range(settings.db_pool_size + settings.db_max_overflow):
                held.append(await engine.connect())
    except TimeoutError:
        return False
    finally:
        for conn in held:
            await conn.close()
    return True


def test_every_staff_route_checks_mfa_before_it_takes_a_connection(app) -> None:  # type: ignore[no-untyped-def]
    """In FastAPI's own solving order, ``staff_with_mfa`` comes before the request's session
    on every route that uses it, and those are every /v1/admin route."""
    found, wrong = set(), []
    for route in _api_routes(app.routes):
        order = _solved_in_order(route.dependant)
        if deps.staff_with_mfa not in order:
            continue
        for method in route.methods or ():
            found.add((method, route.path))
        if db.session_dependency not in order:
            continue
        if order.index(db.session_dependency) < order.index(deps.staff_with_mfa):
            wrong.append(f"{sorted(route.methods or ())} {route.path}")
    admin = {
        (method, route.path)
        for route in _api_routes(app.routes)
        if route.path.startswith("/v1/admin/")
        for method in route.methods or ()
    }
    assert len(admin) > 10 and admin - found == set()
    assert {(m, p) for m, p, _, _ in ROUTES} <= found
    assert wrong == []


@pytest.mark.parametrize(("method", "path", "body", "expected"), ROUTES)
async def test_the_mfa_lookup_runs_with_no_connection_held(
    client: AsyncClient,
    owner_sql: Sql,
    staff,  # type: ignore[no-untyped-def]
    method: str,
    path: str,
    body: dict[str, Any] | None,
    expected: int,
) -> None:
    fake = staff(stop=True)
    request = asyncio.create_task(client.request(method, path, json=body, headers=bearer()))
    try:
        await asyncio.wait_for(fake.entered.wait(), WAIT_S)
        engine = db.get_engine()
        seen = {
            "checked_out": engine.pool.checkedout(),
            "app_transactions": int(owner_sql(APP_IN_TRANSACTION)[0][0]),
            "every_connection_free": await every_connection_free(engine),
        }
    finally:
        fake.go.set()
    r = await request
    assert seen == {"checked_out": 0, "app_transactions": 0, "every_connection_free": True}
    assert r.status_code == expected, r.text
    assert len(fake.asked) == 1


@pytest.mark.parametrize(
    ("answer", "status", "code"),
    [
        pytest.param(True, 201, None, id="mfa-session"),
        pytest.param(False, 401, "mfa_required", id="no-mfa-session"),
        pytest.param(
            ProviderError("WorkOS session lookup failed (TimeoutError)"),
            503,
            None,
            id="lookup-failed",
        ),
        pytest.param(
            ProviderCredentialError("WorkOS session lookup returned 401"),
            503,
            None,
            id="key-refused",
        ),
    ],
)
async def test_a_staff_route_fails_closed_when_mfa_cannot_be_confirmed(
    client: AsyncClient,
    owner_sql: Sql,
    staff,  # type: ignore[no-untyped-def]
    answer: bool | Exception,
    status: int,
    code: str | None,
) -> None:
    """The lookup's answer decides (ADR-029 §8): a session that did not use MFA is ``401
    mfa_required``; a lookup that failed or timed out, or WorkOS refusing our API key, is 503.
    Never access without the check: only a confirmed session stores the rate."""
    staff(answer)
    day = f"2026-02-{(uuid.uuid4().int % 27) + 1:02d}"
    rate = {"currency": "MUR", "rate": "45.5", "rateDate": day, "reason": "test", "confirm": True}
    r = await client.post("/v1/admin/fx/rates", json=rate, headers=bearer())
    assert r.status_code == status, r.text
    if code:
        assert r.json()["code"] == code
    stored = owner_sql(
        "SELECT count(*) FROM fx_rate WHERE currency = 'MUR' AND rate_date = %s", day
    )[0][0]
    assert stored == (1 if status == 201 else 0)
