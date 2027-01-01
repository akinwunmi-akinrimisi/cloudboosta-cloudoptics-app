"""Test fixtures backed by a real PostgreSQL (RLS cannot be tested against SQLite).

Uses ``CLOUDOPTICS_TEST_ADMIN_URL`` (a superuser URL, default: local postgres/postgres).
Each test session creates a throwaway database, migrates it and gives the app role a
login. Database tests are skipped when PostgreSQL is unreachable, unless
``CLOUDOPTICS_REQUIRE_DB=1`` (set in CI) makes that a failure.
"""

from __future__ import annotations

import os
import secrets
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from hypothesis import HealthCheck, settings

# Judge (d) (plan Task 24): 10,000 derandomised examples, no deadline. CI runs test_judge_d.py
# with HYPOTHESIS_PROFILE=judge_d; locally the test module asks for 500.
settings.register_profile(
    "judge_d",
    max_examples=10_000,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
if os.environ.get("HYPOTHESIS_PROFILE"):
    settings.load_profile(os.environ["HYPOTHESIS_PROFILE"])

ADMIN_URL = os.environ.get(
    "CLOUDOPTICS_TEST_ADMIN_URL", "postgresql://postgres:postgres@localhost:5432/postgres"
)
APP_PASSWORD = "app-test-password"  # noqa: S105 - throwaway test database
API_DIR = Path(__file__).resolve().parents[1]


def _with_db(url: str, db: str) -> str:
    return url.rsplit("/", 1)[0] + f"/{db}"


#: pytest's hooks for an exception in ``__del__`` and in a thread.
PytestHooks = tuple[Callable[..., object], Callable[..., object]]


@pytest.fixture(scope="session", autouse=True)
def _log_rules() -> PytestHooks:
    """Every test sees the log rules production runs with (``logs.install``, as the API, the
    worker and the migrations set them), whichever test runs first (PR #270 review, N15).
    pytest's own hooks for an exception in ``__del__`` or in a thread are kept (they make it a
    test warning); test_log_hygiene.py installs and checks ours. Those two print an
    exception's text in the warnings summary (public CI logs): acceptable because a test's data
    is made up, so never put a real secret or a real person's data in a test. Returns pytest's
    hooks."""
    from cloudoptics.platform import logs

    hooks = sys.unraisablehook, threading.excepthook
    logs.install()
    sys.unraisablehook, threading.excepthook = hooks
    return hooks


@pytest.fixture(autouse=True)
def _pytest_hooks_stay(_log_rules: PytestHooks) -> Iterator[None]:
    """pytest's two hooks (``_log_rules``) back in place around each test: the ``app`` and
    ``database`` fixtures and some tests run ``logs.install`` again."""
    sys.unraisablehook, threading.excepthook = _log_rules
    yield
    sys.unraisablehook, threading.excepthook = _log_rules


@pytest.fixture(scope="session")
def database() -> Iterator[dict[str, str]]:
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.environ.get("CLOUDOPTICS_REQUIRE_DB") == "1":
            raise
        pytest.skip(f"PostgreSQL not available: {exc}")
    name = f"cloudoptics_test_{secrets.token_hex(4)}"
    admin.execute(f"CREATE DATABASE {name}")
    owner_url = _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://")

    cfg = Config(str(API_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", owner_url)
    command.upgrade(cfg, "head")
    admin.execute(f"ALTER ROLE cloudoptics_app LOGIN PASSWORD '{APP_PASSWORD}'")

    user_part = owner_url.split("://", 1)[1].split("@", 1)[1]
    app_url = f"postgresql+psycopg://cloudoptics_app:{APP_PASSWORD}@{user_part}"
    try:
        yield {"owner": owner_url, "app": app_url, "name": name}
    finally:
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.close()


@pytest.fixture(scope="session")
def app(database: dict[str, str]):  # type: ignore[no-untyped-def]
    os.environ["CLOUDOPTICS_ENVIRONMENT"] = "test"
    os.environ["CLOUDOPTICS_DATABASE_URL"] = database["owner"]
    os.environ["CLOUDOPTICS_APP_DATABASE_URL"] = database["app"]
    os.environ["CLOUDOPTICS_AUTH_MODE"] = "dev"
    # The suite signs in hundreds of times a minute from one address; test_rate_limits.py
    # turns the limits on (rate_limits fixture).
    os.environ["CLOUDOPTICS_RATE_LIMIT_ENABLED"] = "false"
    from cloudoptics.identity.auth import get_verifier
    from cloudoptics.platform.db import get_engine, get_sessionmaker, get_side_engine
    from cloudoptics.platform.settings import get_settings

    for cached in (get_settings, get_engine, get_side_engine, get_sessionmaker, get_verifier):
        cached.cache_clear()
    from cloudoptics.main import create_app

    return create_app()


@pytest.fixture(scope="session")
def _rates_admin(database: dict[str, str]) -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    conn = psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True)
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _fx_rates_stay_in_their_test(request: pytest.FixtureRequest) -> Iterator[None]:
    """``fx_rate`` is shared by every workspace, so a rate one test adds must not reach the
    next (test_anomalies reads "no NGN rate yet" for today). Removes the rows a test added
    when it ends (review round 2, item 9). Tests without the database pay nothing."""
    if "database" not in request.fixturenames:
        yield
        return
    conn = request.getfixturevalue("_rates_admin")
    row = conn.execute("SELECT coalesce(array_agg(id), '{}') FROM fx_rate").fetchone()
    before = row[0] if row else []
    yield
    conn.execute("DELETE FROM fx_rate WHERE NOT (id = ANY(%s))", (before,))


@pytest.fixture
async def client(app) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
def owner_sql(database: dict[str, str]) -> Iterator[Callable[..., list[tuple[object, ...]]]]:
    """Run SQL as the schema owner (bypasses nothing: tables use FORCE RLS, so the owner
    connects as superuser here to set up and tamper with data)."""
    conn = psycopg.connect(_with_db(ADMIN_URL, database["name"]), autocommit=True)

    def run(sql: str, *params: object) -> list[tuple[object, ...]]:
        cur = conn.execute(sql, params or None)
        return cur.fetchall() if cur.description else []

    yield run
    conn.close()


@pytest.fixture
def login(client: AsyncClient) -> Callable[..., object]:
    async def _login(email: str | None = None, *, mfa: bool = False) -> dict[str, str]:
        email = email or f"user-{secrets.token_hex(3)}@example.com"
        body = {"email": email, "name": "Test User", "mfa": mfa}
        r = await client.post("/v1/dev/token", json=body)
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['accessToken']}"}

    return _login


@pytest.fixture
def fake_aws():  # type: ignore[no-untyped-def]
    from fake_aws import FakeSessionFactory

    from cloudoptics.connectors import service

    factory = FakeSessionFactory()
    service.set_session_factory(factory)
    yield factory
    service.set_session_factory(None)


@pytest.fixture
def quick_create():  # type: ignore[no-untyped-def]
    from cloudoptics.platform.settings import get_settings

    settings = get_settings()
    settings.cfn_quick_create_enabled = True
    yield
    settings.cfn_quick_create_enabled = False


# --- #180 round 4 N6: an internal error in judge (c) fails the test unless it is expected ---


@pytest.fixture
def expect_co_internal_error() -> list[dict[str, str]]:
    """Request this in a test that provokes ``costmap.judge.co_failed`` on purpose; it gets
    the logged fields (class name and raising frame) of each one."""
    return []


@pytest.fixture(autouse=True)
def _no_unexpected_co_internal_error(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    from cloudoptics.costmap import deploy_jobs

    expected = "expect_co_internal_error" in request.fixturenames
    seen: list[dict[str, str]] = (
        request.getfixturevalue("expect_co_internal_error") if expected else []
    )
    real = deploy_jobs._co_internal_error

    def record(exc: BaseException) -> str:
        fields = {"error": type(exc).__name__, "where": deploy_jobs._raised_at(exc)}
        seen.append(fields)
        return real(exc)

    monkeypatch.setattr(deploy_jobs, "_co_internal_error", record)
    yield
    if seen and not expected:
        pytest.fail(f"unexpected costmap.judge.co_failed: {seen}")
