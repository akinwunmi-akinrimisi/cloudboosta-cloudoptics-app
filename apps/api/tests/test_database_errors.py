"""Database errors keep their statement, values and constraint names out of responses and logs.

CI logs are public, and an error's text can hold customer data: SQLAlchemy formats a
statement's parameters into its errors unless ``hide_parameters`` is on (SQLAlchemy 2.0,
``create_engine.hide_parameters``), and PostgreSQL's message names the constraint and, in its
DETAIL, the failing values. So every engine the code builds hides parameters, a database error
that reaches ``main.py`` is answered with a generic problem (500, or 503 ``busy`` as before)
and logged with its types, SQLSTATE and route only, and the rate limiter and the break-glass
request log name only the exception's type when the side connection fails. Any other error
no handler takes is answered and logged the same way (``main.UnhandledErrors``).
"""

from __future__ import annotations

import ast
import logging
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError, StatementError

from cloudoptics import main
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


# --- Any other unhandled error (main.UnhandledErrors) ----------------------------------------


@pytest.fixture
def raising_routes(app: FastAPI) -> Iterator[str]:
    """Test-only routes that raise errors no handler takes, their text holding a marker."""
    marker = f"secret-{secrets.token_hex(4)}"

    async def plain(item: str) -> None:
        raise RuntimeError(f"secret-ish text {marker}")

    async def chained() -> None:
        try:
            {}[marker]
        except KeyError as exc:
            raise ValueError(marker) from exc

    async def midway() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            yield b"["
            raise RuntimeError(marker)

        return StreamingResponse(body(), media_type="application/json")

    class DriverError(Exception):
        """What a driver error carries: its SQLSTATE (malformed for "odd" and "long")."""

        def __init__(self, sqlstate: str) -> None:
            super().__init__(marker)
            self.sqlstate = sqlstate

    async def committed(which: str) -> None:
        """What Starlette raises when a commit after the response has started fails."""
        sqlstate = {"unique": "23505", "odd": f"2350\n{marker}", "long": f"23505\n{marker}"}[which]
        raise RuntimeError("response already started") from IntegrityError(
            f"INSERT {marker}", {"v": marker}, DriverError(sqlstate)
        )

    before = len(app.router.routes)
    app.add_api_route("/__test/boom/{item}", plain)
    app.add_api_route("/__test/chained", chained)
    app.add_api_route("/__test/midway", midway)
    app.add_api_route("/__test/committed/{which}", committed)
    yield marker
    del app.router.routes[before:]


async def test_any_other_error_is_the_generic_500_with_the_headers(
    app: FastAPI, raising_routes: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"/__test/boom/{raising_routes}")  # nothing is raised to the server
    assert r.status_code == 500, r.text
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json() == {
        "type": "about:blank",
        "title": "Something went wrong on our side. Try again later.",
        "status": 500,
        "instance": f"/__test/boom/{raising_routes}",
        "code": "internal_error",
    }
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert r.headers["cache-control"] == "no-store, max-age=0"
    assert "secret-ish" not in r.text
    [logged] = [rec for rec in caplog.records if rec.name == "cloudoptics.main"]
    message = logged.getMessage()
    assert logged.levelname == "ERROR" and logged.exc_info is None
    assert message.startswith("unhandled error RuntimeError (no cause) at ")
    assert message.endswith(" on GET /__test/boom/{item}")  # the template, not the value
    ours = "\n".join(rec.getMessage() for rec in caplog.records if rec.name != "httpx")
    assert raising_routes not in ours and "secret-ish" not in ours
    assert "Traceback" not in caplog.text


async def test_the_log_names_the_cause_by_type(
    app: FastAPI, raising_routes: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/__test/chained")
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    [logged] = [rec for rec in caplog.records if rec.name == "cloudoptics.main"]
    assert logged.getMessage().startswith("unhandled error ValueError (KeyError) at ")
    assert raising_routes not in caplog.text


@pytest.mark.parametrize(
    ("which", "named"),
    [
        ("unique", "IntegrityError, SQLSTATE 23505"),
        ("odd", "IntegrityError"),
        ("long", "IntegrityError"),  # five valid characters, then more
    ],
)
async def test_a_database_cause_adds_its_sqlstate(
    app: FastAPI,
    raising_routes: str,
    caplog: pytest.LogCaptureFixture,
    which: str,
    named: str,
) -> None:
    """A well-formed SQLSTATE is named; anything else is left out."""
    caplog.set_level(logging.DEBUG)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"/__test/committed/{which}")
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    [logged] = [rec for rec in caplog.records if rec.name == "cloudoptics.main"]
    message = logged.getMessage()
    assert message.startswith(f"unhandled error RuntimeError ({named}) at ")
    assert message.endswith(" on GET /__test/committed/{which}")
    assert "\n" not in message and raising_routes not in caplog.text


async def test_a_response_that_fails_midway_is_cut_off(
    app: FastAPI, raising_routes: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Its status is already sent, so it cannot become a 500: the server is handed an error
    with no cause attached, so its traceback holds no text of the original."""
    caplog.set_level(logging.DEBUG)
    with pytest.raises(main.ResponseAbortedError) as raised:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            await c.get("/__test/midway")
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    [logged] = [rec for rec in caplog.records if rec.name == "cloudoptics.main"]
    assert logged.getMessage().startswith("unhandled error RuntimeError (no cause) at ")
    assert raising_routes not in caplog.text


# --- Log lines name exceptions by type -------------------------------------------------------

#: Log calls that pass an exception's own text, each because the text is ours and holds no
#: values: ``ProviderError`` (identity/auth.py), an unreadable anchor, and a refused billing
#: webhook's ``SignatureError`` (billing/signatures.py and the providers raise it with fixed
#: reasons only; the route logs the reason, OWASP ASVS 5.0 16.3.3).
TEXT_ALLOWED = {
    ("identity/auth.py", "sign-in provider error: %s"),
    ("identity/deps.py", "MFA lookup failed: %s"),
    ("identity/deps.py", "staff session check failed: %s"),
    ("audit/anchor.py", "audit anchor not written: %s"),
    ("billing/routes.py", "billing: %s webhook refused: %s"),
}
#: Log calls that pass text from outside, escaped with ``repr()`` so it stays on one line:
#: PyJWT's refusal can quote the token's unverified header.
ESCAPED_ALLOWED = {("identity/auth.py", "rejected bearer token: %s %s")}
LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}


def _escaped(v: ast.AST, arg: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Whether ``v`` reaches the log call inside ``repr()``."""
    while v is not arg:
        v = parents[v]
        if isinstance(v, ast.Call) and ast.unparse(v.func) == "repr":
            return True
    return False


def _exception_text_logged() -> list[tuple[str, str, bool]]:
    """Log calls that pass a caught exception as it is (``%s`` of it, ``str()`` or an
    f-string), log a traceback (``log.exception``, ``exc_info``), in the API's source; each
    with whether every such value is escaped with ``repr()``."""
    src = API_DIR / "src" / "cloudoptics"
    found = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in LEVELS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("log", "logger")
            ):
                continue
            caught, up = set(), node
            while up in parents:
                up = parents[up]
                if isinstance(up, ast.ExceptHandler) and up.name:
                    caught.add(up.name)
            values = [*node.args, *(k.value for k in node.keywords)]
            raw = [
                _escaped(v, arg, parents)
                for arg in values
                for v in ast.walk(arg)
                if isinstance(v, ast.Name)
                and v.id in caught
                and (
                    v is arg
                    or (isinstance(parents[v], ast.Call) and ast.unparse(parents[v].func) == "str")
                    or isinstance(parents[v], ast.FormattedValue)
                )
            ]
            traceback = node.func.attr == "exception" or any(
                k.arg == "exc_info" for k in node.keywords
            )
            if raw or traceback:
                message = node.args[0].value if node.args else ""  # type: ignore[attr-defined]
                escaped = bool(raw) and all(raw) and not traceback
                found.append((path.relative_to(src).as_posix(), str(message), escaped))
    return found


def test_log_lines_name_exceptions_by_type() -> None:
    """An exception's text can hold a statement's values, an address or a URL with its query;
    log lines carry its type (and a code or status) instead."""
    found = _exception_text_logged()
    assert ("identity/auth.py", "sign-in provider error: %s", False) in found  # it finds them
    assert [f for f in found if not f[2] and f[:2] not in TEXT_ALLOWED] == []
    assert {f[:2] for f in found if f[2]} == ESCAPED_ALLOWED


def test_a_failed_email_is_logged_by_its_code() -> None:
    from cloudoptics.notifications.email import EmailError, failure

    sent = EmailError("postmark_422: 300: Invalid 'To' address: 'someone@example.com'")
    assert failure(sent) == "postmark_422"
    assert failure(EmailError("postmark_unreachable: ConnectError")) == "postmark_unreachable"
    assert failure(TimeoutError("someone@example.com")) == "TimeoutError"
