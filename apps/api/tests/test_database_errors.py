"""Database errors keep their statement, values and constraint names out of responses and logs.

CI logs are public, and an error's text can hold customer data: SQLAlchemy formats a
statement's parameters into its errors unless ``hide_parameters`` is on (SQLAlchemy 2.0,
``create_engine.hide_parameters``), and PostgreSQL's message names the constraint and, in its
DETAIL, the failing values. So every engine the code builds hides parameters, a database error
that reaches ``main.py`` is answered with a generic problem (500, or 503 ``busy`` as before)
and logged with its types, SQLSTATE and route only, and the rate limiter and the break-glass
request log name only the exception's type when the side connection fails.
"""

from __future__ import annotations

import ast
import logging
import secrets
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, StatementError

from cloudoptics.identity.deps import Session
from cloudoptics.platform import db, ratelimit
from cloudoptics.platform.settings import get_settings
from cloudoptics.support import service as support

API_DIR = Path(__file__).resolve().parents[1]
# Engines built outside platform/db.py: the migrations, and the restore drill's (its logs are
# a workflow's).
OTHER_ENGINES = (
    API_DIR / "migrations" / "env.py",
    API_DIR.parents[1] / "infra" / "digitalocean" / "restore_test.py",
)
ENGINE_FACTORIES = ("create_engine", "create_async_engine")


def test_every_engine_hides_statement_parameters(app) -> None:  # type: ignore[no-untyped-def]
    for factory in (db.get_engine, db.get_side_engine, db.get_probe_engine):
        assert factory().sync_engine.hide_parameters is True, factory.__name__


@pytest.mark.parametrize("source", OTHER_ENGINES, ids=lambda p: p.name)
def test_the_other_engines_hide_them_too(source: Path) -> None:
    calls = [
        node
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ENGINE_FACTORIES
    ]
    assert calls, f"{source.name} builds an engine"
    for call in calls:
        hide = [k for k in call.keywords if k.arg == "hide_parameters"]
        assert hide and isinstance(hide[0].value, ast.Constant) and hide[0].value.value is True


async def test_an_error_from_the_engine_does_not_show_the_values(app) -> None:  # type: ignore[no-untyped-def]
    secret = f"value-{secrets.token_hex(4)}"
    with pytest.raises(StatementError) as raised:
        async with db.get_engine().connect() as conn:
            await conn.execute(text("SELECT CAST(:v AS integer) + :w"), {"v": "x", "w": secret})
    assert secret not in str(raised.value)
    assert "hide_parameters" in str(raised.value)


@pytest.fixture
def failing_routes(app: FastAPI) -> Iterator[str]:
    """Test-only routes that fail in the database: an integer cast of a value (the server's
    message quotes it) and a unique violation (its DETAIL names the key and the value)."""
    marker = f"secret-{secrets.token_hex(4)}"

    async def cast(session: Session) -> None:
        await session.execute(text("SELECT CAST(:v AS integer)"), {"v": marker})

    async def duplicate(session: Session) -> None:
        await session.execute(
            text("CREATE TEMP TABLE twice (k text CONSTRAINT twice_k_secret_key UNIQUE)")
        )
        await session.execute(text("INSERT INTO twice VALUES (:v), (:v)"), {"v": marker})

    before = len(app.router.routes)
    app.add_api_route("/__test/db-cast", cast)
    app.add_api_route("/__test/db-duplicate", duplicate)
    yield marker
    del app.router.routes[before:]


@pytest.mark.parametrize("path", ["/__test/db-cast", "/__test/db-duplicate"])
async def test_a_database_error_is_a_generic_500(
    app: FastAPI, failing_routes: str, path: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get(path)
    assert r.status_code == 500, r.text
    assert r.headers["content-type"] == "application/problem+json"
    body = r.json()
    assert body["code"] == "internal_error" and body["instance"] == path
    for leak in (failing_routes, "SELECT", "INSERT", "twice", "CAST", "integer", "Key ("):
        assert leak not in r.text, leak
        assert leak not in caplog.text, leak
    [logged] = [rec for rec in caplog.records if rec.name == "cloudoptics.main"]
    assert logged.levelname == "ERROR"
    message = logged.getMessage()
    assert message.startswith("database error ") and f"GET {path}" in message
    assert "SQLSTATE 22P02" in message or "SQLSTATE 23505" in message
    assert logged.exc_info is None  # no traceback: its frames would print the values


async def test_busy_stays_503(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    class RefusedError(Exception):
        sqlstate = "53300"

    async def busy(session: Session) -> None:
        raise OperationalError("SELECT secret", {"p": "secret"}, RefusedError("too many clients"))

    before = len(app.router.routes)
    app.add_api_route("/__test/db-busy", busy)
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/__test/db-busy")
    finally:
        del app.router.routes[before:]
    assert r.status_code == 503 and r.json()["code"] == "busy"
    assert "secret" not in r.text


class _Refusing:
    """A side engine whose connection fails with a message that holds a value."""

    def __init__(self, message: str) -> None:
        self.message = message

    def connect(self) -> Any:
        raise OperationalError(f"INSERT {self.message}", {"v": self.message}, OSError(self.message))


async def test_the_rate_limiter_logs_the_error_type_only(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    marker = f"secret-{secrets.token_hex(4)}"
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(ratelimit, "get_side_engine", lambda: _Refusing(marker))
    monkeypatch.setattr(ratelimit, "_local", ratelimit._LocalCounts())
    caplog.set_level(logging.DEBUG)
    await ratelimit.hit("user:x", 100, "user")
    assert "rate limit not checked" in caplog.text and "OperationalError" in caplog.text
    assert marker not in caplog.text


async def test_the_support_request_log_logs_the_error_type_only(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from fastapi import HTTPException

    marker = f"secret-{secrets.token_hex(4)}"
    monkeypatch.setattr(support, "get_side_engine", lambda: _Refusing(marker))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(HTTPException):
        await support.record_request(uuid.uuid4(), uuid.uuid4(), "GET", "/x", allowed=True)
    assert "OperationalError" in caplog.text
    assert marker not in caplog.text
