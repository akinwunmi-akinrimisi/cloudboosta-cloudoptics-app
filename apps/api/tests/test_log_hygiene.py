"""LOG-HYGIENE: no log line, traceback or error report carries a customer's personal data, a
secret or an SQL parameter value; logs carry ids, error types, SQLSTATEs and constraint names
(docs/06 NFR-OBS-01, FR-SEC-08; docs/10 T7; docs/11f release checklist;
``cloudoptics/platform/logs.py``).

Each test plants a recognisable email address and token, drives a real failure (PostgreSQL's
own errors, a real uvicorn server, a real Procrastinate worker) and reads the log output as
the process's handlers write it. A planted value that shows up anywhere fails the test; each
test also checks that the line still says what failed, so an empty log cannot pass.

Two layers are tested apart: the handlers that log a database error (with Python's plain log
records, ``plain_records``), and the process-wide rules ``logs.install`` sets (the API's
``create_app`` runs it, so tests that take ``app`` have them) for what libraries log.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import errno
import inspect
import io
import logging
import re
import secrets
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import procrastinate
import pytest
import structlog
from fastapi import APIRouter
from fastapi.routing import APIRoute
from httpx import AsyncClient
from procrastinate import testing
from sqlalchemy import create_engine, pool, text
from sqlalchemy.exc import DataError, IntegrityError, ProgrammingError
from test_identity import create_tenant

EMAIL = f"leak-{secrets.token_hex(4)}@planted.example"
TOKEN = f"tok_{secrets.token_hex(16)}"
PLANTED = (EMAIL, TOKEN)

API = Path(__file__).resolve().parents[1]
SRC = API / "src" / "cloudoptics"

MISSING_TABLE = text("SELECT x FROM log_hygiene_no_such_table WHERE x = :e")
NOT_A_NUMBER = text("SELECT CAST(:e AS integer)")
ADD_USER = text("INSERT INTO app_user (id, email, auth_subject) VALUES (gen_random_uuid(), :e, :s)")
FAILING_HIT = text("SELECT CAST(:bucket AS integer) AS hits, :w AS remaining")


def leaked(text_: str) -> list[str]:
    return [value for value in PLANTED if value in text_]


def formatted(records: list[logging.LogRecord]) -> str:
    """The records as a handler writes them: message and traceback."""
    return "\n".join(
        logging.Formatter("%(levelname)s %(name)s %(message)s").format(r) for r in records
    )


@pytest.fixture
def plain_records() -> Iterator[None]:
    """Python's own log records, without ``logs.install``'s rules: a handler's line must be
    safe by itself (scripts and tests run without them)."""
    before = logging.getLogRecordFactory()
    logging.setLogRecordFactory(logging.LogRecord)
    try:
        yield
    finally:
        logging.setLogRecordFactory(before)


def unique_violation(owner_url: str) -> IntegrityError:
    """A real unique violation on the planted email, as PostgreSQL reports it to a role that
    may read the row (here the schema owner; a table without row-level security does the same
    for the app): its DETAIL names the email. Rolled back, so nothing is left."""
    engine = create_engine(owner_url, poolclass=pool.NullPool, hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.execute(ADD_USER, {"e": EMAIL, "s": f"{TOKEN}-1"})
            try:
                conn.execute(ADD_USER, {"e": EMAIL, "s": f"{TOKEN}-2"})
            except IntegrityError as exc:
                error = exc
            else:  # pragma: no cover - the table has a unique email
                raise AssertionError("no unique violation")
            conn.rollback()
    finally:
        engine.dispose()
    assert EMAIL in str(error), "the planted email must be in the error's own text"
    return error


# --- 1. SQL parameters: the engines hide them ---------------------------------------------------


async def test_the_app_engines_keep_bound_parameters_out_of_their_errors(app) -> None:  # type: ignore[no-untyped-def]
    """SQLAlchemy formats a statement's bound parameters into ``str(exc)`` unless the engine
    has ``hide_parameters`` (SQLAlchemy 2.1, create_engine.hide_parameters)."""
    from cloudoptics.platform.db import get_engine, get_probe_engine, get_side_engine

    for engine in (get_engine(), get_side_engine(), get_probe_engine()):
        async with engine.connect() as conn:
            with pytest.raises(ProgrammingError) as caught:
                await conn.execute(MISSING_TABLE, {"e": EMAIL})
        said = str(caught.value)
        assert not leaked(said), said
        assert "log_hygiene_no_such_table" in said  # it still says what failed


def test_the_migrations_engine_hides_bound_parameters() -> None:
    """Migrations run with ``migrations/env.py``'s engine; a failed one prints its error."""
    tree = ast.parse((API / "migrations" / "env.py").read_text(encoding="utf-8"))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "create_engine"
    ]
    assert calls, "env.py builds no engine"
    for call in calls:
        hide = [k.value for k in call.keywords if k.arg == "hide_parameters"]
        assert hide and isinstance(hide[0], ast.Constant) and hide[0].value is True


# --- 2. the handlers that log a database error log its summary only -----------------------------


async def test_a_funnel_event_not_recorded_logs_no_values(  # type: ignore[no-untyped-def]
    app, client: AsyncClient, login, plain_records, caplog
) -> None:
    from cloudoptics.analytics import funnel
    from cloudoptics.platform.db import get_sessionmaker, scope

    tenant = await create_tenant(client, await login())
    with caplog.at_level(logging.WARNING, logger="cloudoptics.analytics.funnel"):
        async with get_sessionmaker()() as session, session.begin():
            await scope(session, tenant_id=uuid.UUID(tenant["id"]))
            # Longer than the column's CHECK allows: PostgreSQL refuses the row.
            await funnel.emit(
                session, "connect_started", tenant_id=uuid.UUID(tenant["id"]), detail=EMAIL * 2
            )
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert "funnel event connect_started not recorded: IntegrityError (CheckViolation" in said
    assert "SQLSTATE 23514, constraint funnel_event_detail_check" in said


async def test_a_rate_limit_not_checked_logs_no_values(  # type: ignore[no-untyped-def]
    app, plain_records, caplog, monkeypatch
) -> None:
    from cloudoptics.platform import ratelimit
    from cloudoptics.platform.settings import get_settings

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    # PostgreSQL's own message repeats the value: invalid input syntax ... "<bucket>".
    monkeypatch.setattr(ratelimit, "HIT", FAILING_HIT)
    with caplog.at_level(logging.WARNING, logger="cloudoptics.platform.ratelimit"):
        await ratelimit.hit(EMAIL, 10, "log-hygiene")
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert "rate limit not checked for log-hygiene" in said
    assert "DataError (InvalidTextRepresentation, SQLSTATE 22P02)" in said


async def test_a_support_request_not_recorded_logs_no_values(  # type: ignore[no-untyped-def]
    app, plain_records, caplog
) -> None:
    from fastapi import HTTPException

    from cloudoptics.support import service

    grant = uuid.uuid4()  # no such grant: the foreign key refuses the row
    with (
        caplog.at_level(logging.ERROR, logger="cloudoptics.support.service"),
        pytest.raises(HTTPException),
    ):
        await service.record_request(
            grant, uuid.uuid4(), "GET", f"/v1/x/{TOKEN}/{EMAIL}", allowed=True
        )
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert f"support access request not recorded for grant {grant}" in said
    assert "IntegrityError (ForeignKeyViolation, SQLSTATE 23503" in said


async def test_a_failed_export_logs_no_values(  # type: ignore[no-untyped-def]
    app, client: AsyncClient, login, owner_sql, plain_records, caplog, monkeypatch
) -> None:
    from cloudoptics.exports import jobs, service

    tenant = await create_tenant(client, await login())
    user = owner_sql("SELECT user_id FROM membership WHERE tenant_id = %s", tenant["id"])[0][0]
    export_id = uuid.uuid4()
    owner_sql(
        "INSERT INTO export_job (id, tenant_id, requested_by, kind, file_name) "
        "VALUES (%s, %s, %s, 'budgets', 'budgets.csv')",
        export_id,
        tenant["id"],
        user,
    )

    async def failing(session, spec):  # type: ignore[no-untyped-def]
        await session.execute(NOT_A_NUMBER, {"e": EMAIL})

    monkeypatch.setattr(service, "count", failing)
    with caplog.at_level(logging.DEBUG, logger="cloudoptics.exports.jobs"):
        assert await jobs.generate(tenant["id"], str(export_id)) == "failed"
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert (
        f"export {export_id} failed: DataError (InvalidTextRepresentation, SQLSTATE 22P02)" in said
    )


async def test_scan_progress_not_recorded_logs_no_values(  # type: ignore[no-untyped-def]
    app, plain_records, caplog, monkeypatch
) -> None:
    from cloudoptics.inventory import scanner

    monkeypatch.setattr(scanner, "PROGRESS_SECONDS", 0.01)
    with caplog.at_level(logging.WARNING, logger="cloudoptics.inventory.scanner"):
        # Not a run id: PostgreSQL's message repeats it (invalid input syntax for type uuid).
        task = asyncio.create_task(
            scanner._report_progress(uuid.uuid4(), EMAIL, scanner.ScanProgress(1, 1.0))  # type: ignore[arg-type]
        )
        for _ in range(400):
            if caplog.records:
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert "could not record scan progress: DataError (InvalidTextRepresentation" in said


# --- 2 and 3. what libraries log: tracebacks, exceptions as arguments, structlog ----------------


async def test_an_exception_given_to_a_log_line_is_logged_as_its_summary(  # type: ignore[no-untyped-def]
    app, database, caplog
) -> None:
    error = unique_violation(database["owner"])
    log = logging.getLogger("cloudoptics.log_hygiene")
    with caplog.at_level(logging.WARNING, logger="cloudoptics.log_hygiene"):
        log.warning("not saved: %s", error)
        log.warning("not saved: %(error)s", {"error": error})
        log.warning(error)  # the exception as the message, as uvicorn logs a failed bind
        try:
            raise error
        except IntegrityError:
            log.exception("not saved")
    said = formatted(caplog.records)
    assert not leaked(said), said
    summary = "IntegrityError (UniqueViolation, SQLSTATE 23505, constraint app_user_email_key)"
    assert said.count(summary) >= 4, said
    assert "Traceback (most recent call last)" in said and "test_log_hygiene.py" in said


async def test_structlog_shows_no_local_variables_and_no_messages(app, database, capsys) -> None:  # type: ignore[no-untyped-def]
    """structlog's default renderer uses Rich's traceback with ``show_locals=True`` when Rich is
    installed (structlog 26.1.0 ``RichTracebackFormatter``; Rich is in our dev and CI
    environments through pip-audit), and the plain one prints the message."""
    error = unique_violation(database["owner"])
    log = structlog.get_logger("log_hygiene")

    def refuse(token: str) -> None:
        held = {"token": token, "email": EMAIL}
        raise RuntimeError(f"refused {held['token']}")

    try:
        refuse(TOKEN)
    except RuntimeError:
        log.exception("log_hygiene.refused")
    log.warning("log_hygiene.not_saved", error=error)
    out = capsys.readouterr()
    said = out.out + out.err
    assert not leaked(said), said
    assert "log_hygiene.refused" in said and "RuntimeError" in said and "in refuse" in said
    assert "IntegrityError (UniqueViolation, SQLSTATE 23505" in said


async def test_an_uncaught_exception_is_printed_without_its_values(app, database, capsys) -> None:  # type: ignore[no-untyped-def]
    error = unique_violation(database["owner"])
    try:
        raise error
    except IntegrityError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    said = capsys.readouterr().err
    assert not leaked(said), said
    assert "IntegrityError (UniqueViolation, SQLSTATE 23505" in said


# --- 2 and 6. a real uvicorn server: a failed request and the access log ------------------------


@contextlib.contextmanager
def uvicorn_output() -> Iterator[io.StringIO]:
    """What uvicorn's own handlers write (its default ``LOGGING_CONFIG``, the one the image
    runs: ``uvicorn cloudoptics.main:app`` with no ``--log-config``), with its formatters.
    Added after ``uvicorn.Config``, which applies that configuration."""
    from uvicorn.config import LOGGING_CONFIG
    from uvicorn.logging import AccessFormatter, DefaultFormatter

    stream = io.StringIO()
    formats = LOGGING_CONFIG["formatters"]
    added = []
    for name, formatter in (
        ("uvicorn", DefaultFormatter(formats["default"]["fmt"], use_colors=False)),
        ("uvicorn.access", AccessFormatter(formats["access"]["fmt"], use_colors=False)),
    ):
        handler = logging.StreamHandler(stream)
        handler.setFormatter(formatter)
        logging.getLogger(name).addHandler(handler)
        added.append((name, handler))
    try:
        yield stream
    finally:
        for name, handler in added:
            logging.getLogger(name).removeHandler(handler)


@contextlib.asynccontextmanager
async def served(asgi: Any) -> AsyncIterator[tuple[str, io.StringIO]]:
    """``asgi`` on a real uvicorn server on a free local port: its base URL and what
    uvicorn's handlers wrote."""
    import uvicorn

    config = uvicorn.Config(asgi, host="127.0.0.1", port=0, lifespan="off", log_level="info")
    server = uvicorn.Server(config)
    with uvicorn_output() as output:
        task = asyncio.create_task(server.serve())
        for _ in range(600):
            if server.started or task.done():
                break
            await asyncio.sleep(0.05)
        assert server.started, "uvicorn did not start"
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            yield f"http://127.0.0.1:{port}", output
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=30)


async def test_uvicorn_logs_neither_a_failed_request_s_values_nor_any_query(  # type: ignore[no-untyped-def]
    app, database
) -> None:
    from cloudoptics.main import create_app

    api = create_app()  # the process the image runs: uvicorn imports create_app's app
    router = APIRouter()
    error = unique_violation(database["owner"])

    @router.get("/v1/log-hygiene/failing")
    async def failing() -> None:
        raise error

    api.include_router(router)
    async with served(api) as (base, output), httpx.AsyncClient(base_url=base) as http:
        failed = await http.get(f"/v1/log-hygiene/failing?email={EMAIL}&token={TOKEN}")
        fine = await http.get(f"/healthz?invite={TOKEN}")
    assert failed.status_code == 500 and fine.status_code == 200
    said = output.getvalue()
    assert not leaked(said), said
    assert "Exception in ASGI application" in said
    assert "IntegrityError (UniqueViolation, SQLSTATE 23505, constraint app_user_email_key)" in said
    assert '"GET /v1/log-hygiene/failing?[query hidden] HTTP/1.1" 500' in said
    assert '"GET /healthz?[query hidden] HTTP/1.1" 200' in said


def test_no_api_route_takes_a_secret_or_a_person_s_details_in_its_url(app) -> None:  # type: ignore[no-untyped-def]
    """Item 6: tokens (invite, connect, sign-in codes, the weekly review link) travel in the
    body or a header, or stay in the browser (the review link's ``#`` part); an access log of
    the path holds ids only. The access log drops the query string anyway (test above)."""
    from fastapi.dependencies.models import Dependant

    def url_params(dependant: Dependant) -> list[Any]:
        found = [*dependant.query_params, *dependant.path_params]
        for sub in dependant.dependencies:
            found += url_params(sub)
        return found

    def api_routes(routes: list[Any]) -> list[APIRoute]:
        """FastAPI 0.169 keeps an included router as one route holding the router's own."""
        found: list[APIRoute] = []
        for route in routes:
            if isinstance(route, APIRoute):
                found.append(route)
            elif (inner := getattr(route, "original_router", None)) is not None:
                found += api_routes(inner.routes)
        return found

    # The name in the URL (the alias) is what the access log shows.
    secretive = re.compile(
        r"token|secret|password|email|signature|^(code|state|key|session|sig|invite)$"
    )
    routes = api_routes(app.routes)
    assert len(routes) > 100
    seen, found = set(), []
    for route in routes:
        for param in url_params(route.dependant):
            seen.add(param.alias)
            if secretive.search(param.alias.lower()):
                found.append(f"{route.path} {param.alias}")
    assert {"tenant_id", "status"} <= seen  # it reads the routes' parameters
    assert not found, found


# --- 4. Procrastinate: a failed job's line, and every task's arguments --------------------------


async def test_a_failed_job_logs_neither_its_arguments_nor_its_error_s_values(  # type: ignore[no-untyped-def]
    app, database, caplog
) -> None:
    """Procrastinate 3.12.0 logs ``Starting job <call_string>`` at INFO and ``Job <call_string>
    ended with status: Error`` with the traceback (``worker.py``); ``call_string`` repeats every
    argument (``jobs.py``)."""
    error = unique_violation(database["owner"])
    queue = procrastinate.App(connector=testing.InMemoryConnector())

    @queue.task(name="log_hygiene.failing", queue="log_hygiene")
    async def failing(tenant_id: str, email: str, token: str) -> None:
        held = {"email": email, "token": token}  # in scope when it fails
        assert held
        raise error

    tenant = str(uuid.uuid4())
    async with queue.open_async():
        await failing.defer_async(tenant_id=tenant, email=EMAIL, token=TOKEN)
        with caplog.at_level(logging.DEBUG, logger="procrastinate"):
            await queue.run_worker_async(
                wait=False, queues=["log_hygiene"], install_signal_handlers=False
            )
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert f"log_hygiene.failing[1](tenant_id='{tenant}', email=[hidden], token=[hidden])" in said
    assert "ended with status: Error" in said
    assert "IntegrityError (UniqueViolation, SQLSTATE 23505, constraint app_user_email_key)" in said


#: Task arguments that are not ids but carry no personal data or secret, with why.
NOT_PERSONAL = {
    "stack_name": "the CloudFormation stack's name (connection.verify_removed)",
}
PERSONAL = re.compile(r"email|name|address|phone|token|secret|password|subject|body|message")


def test_no_job_argument_carries_personal_data_or_a_secret() -> None:
    """Every task passes ids (and periods, hashes, counts); a person's details are read from
    the database by the job. The job line hides any argument that is not an id anyway."""
    from cloudoptics.platform.jobs import get_job_app

    tasks = get_job_app().tasks
    assert len(tasks) > 50
    found = []
    for name, task in tasks.items():
        for arg in inspect.signature(task.func).parameters:
            if PERSONAL.search(arg) and arg not in NOT_PERSONAL:
                found.append(f"{name}({arg})")
    assert not found, found


# --- 5. the worker sets the same rules ----------------------------------------------------------


async def test_the_worker_makes_its_logs_safe_before_it_runs_a_job(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics import worker
    from cloudoptics.platform import jobs, settings

    seen: dict[str, Any] = {}

    class Queue:
        def replace_connector(self, _connector: object) -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext()

        @contextlib.asynccontextmanager
        async def open_async(self) -> AsyncIterator[None]:
            yield

        async def run_worker_async(self, **_kw: object) -> None:
            seen["record"] = logging.getLogRecordFactory()
            seen["hook"] = sys.excepthook

    before = logging.getLogRecordFactory(), sys.excepthook
    logging.setLogRecordFactory(logging.LogRecord)
    sys.excepthook = sys.__excepthook__
    try:
        monkeypatch.setattr(worker, "get_job_app", Queue)
        monkeypatch.setattr(jobs, "worker_connector", lambda: None)
        monkeypatch.setattr(
            settings.Settings, "require_aws_connection_settings", lambda _self: None
        )
        await worker.main()
    finally:
        logging.setLogRecordFactory(before[0])
        sys.excepthook = before[1]
    assert getattr(seen["record"], "__name__", "") == "SafeLogRecord"
    assert seen["hook"] is not sys.__excepthook__


# --- the summary itself -------------------------------------------------------------------------


def test_the_summary_names_only_the_class_sqlstate_and_constraint() -> None:
    import psycopg

    from cloudoptics.platform.logs import error_summary

    class Faked(psycopg.errors.UniqueViolation):
        """A driver error whose fields are not PostgreSQL's shapes (text from elsewhere)."""

        @property
        def sqlstate(self) -> str:  # type: ignore[override]
            return f"23505\n{TOKEN}"

        @property
        def diag(self) -> Any:  # type: ignore[override]
            return SimpleNamespace(constraint_name=f"app_user_email_key {TOKEN}")

    assert error_summary(Faked(f"duplicate {EMAIL}")) == "Faked"
    assert error_summary(ValueError(EMAIL)) == "ValueError"
    in_use = errno.errorcode[errno.EADDRINUSE]  # EADDRINUSE; WSAEADDRINUSE on Windows
    assert error_summary(OSError(errno.EADDRINUSE, f"{EMAIL} in use")) == f"OSError ({in_use})"
    assert error_summary(OSError(EMAIL)) == "OSError"
    group = ExceptionGroup("two", [ValueError(EMAIL), KeyError(TOKEN)])
    assert error_summary(group) == "ExceptionGroup (ValueError; KeyError)"
    statement = DataError("SELECT 1", {"e": EMAIL}, ValueError(EMAIL))
    assert error_summary(statement) == "DataError (ValueError)"


#: The exceptions whose message is logged (``logs.OwnWords``), with why it is safe.
OWN_WORDS = {
    "RolesAnywhereError": "our words, an HTTP status and AWS's error message about our own "
    "certificate and role (connectors/rolesanywhere.py); RB-20 and RB-34 act on them",
    "StaleAlertNotSentError": "a date and 'sent to nobody' (fx/stale.py); RB-27 quotes it",
    "SignatureError": "fixed reasons (billing/signatures.py); RB-26 quotes them",
    "ProviderError": "our words, an HTTP status and a type name (identity/auth.py)",
    "ProviderCredentialError": "ProviderError's: our words and an HTTP status",
}


def test_only_the_listed_exceptions_have_their_message_logged(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.billing.signatures import SignatureError
    from cloudoptics.connectors.rolesanywhere import RolesAnywhereError
    from cloudoptics.platform.jobs import get_job_app
    from cloudoptics.platform.logs import OwnWords, error_summary, reason_text

    get_job_app()  # with create_app (``app``), every module that defines one is imported

    def subclasses(cls: type) -> set[type]:
        found: set[type] = set()
        for sub in cls.__subclasses__():
            found |= {sub, *subclasses(sub)}
        return found

    assert {c.__name__ for c in subclasses(OwnWords)} == set(OWN_WORDS)
    said = error_summary(RolesAnywhereError("CreateSession failed: HTTP 403\nUntrusted"))
    assert said == "RolesAnywhereError: CreateSession failed: HTTP 403 Untrusted"
    assert reason_text(SignatureError("no signature\nmatches")) == "no signature matches"
    assert reason_text(ValueError(EMAIL)) == "ValueError"


# --- the source scan: database errors are logged through the summary ----------------------------

#: Exception types a database error can be caught as.
DB_CATCHES = re.compile(
    r"^(BaseException|Exception|SQLAlchemyError|DBAPIError|StatementError|IntegrityError|"
    r"OperationalError|DataError|ProgrammingError|InternalError|DatabaseError|Error|"
    r"psycopg\.\w+|errors\.\w+)$"
)
LOG_METHODS = {"debug", "info", "warning", "warn", "error", "critical", "exception", "log", "msg"}
RAW_ATTRIBUTES = {"args", "orig", "params", "statement", "diag", "pgerror", "detail"}


def _caught(handler: ast.ExceptHandler) -> list[str]:
    if handler.type is None:
        return ["BaseException"]
    nodes = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return [ast.unparse(n) for n in nodes]


def _raw(node: ast.AST, name: str) -> bool:
    """``node`` hands the exception's text to the log line."""
    if isinstance(node, ast.Name):
        return node.id == name
    if isinstance(node, ast.Attribute):
        return node.attr in RAW_ATTRIBUTES and _raw(node.value, name)
    if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"str", "repr", "format"}:
        return any(_raw(a, name) for a in node.args)
    if isinstance(node, ast.JoinedStr):
        return any(_raw(v.value, name) for v in node.values if isinstance(v, ast.FormattedValue))
    if isinstance(node, ast.BinOp):  # "%s" % exc
        return _raw(node.left, name) or _raw(node.right, name)
    if isinstance(node, ast.Tuple):
        return any(_raw(e, name) for e in node.elts)
    return False


def unsafe_log_calls(source: str) -> list[int]:
    """Lines where a handler that can catch a database error logs its text or traceback."""
    found = []
    for handler in ast.walk(ast.parse(source)):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        if not any(DB_CATCHES.match(t) for t in _caught(handler)):
            continue
        for node in ast.walk(handler):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if (
                node.func.attr not in LOG_METHODS
                or "log" not in ast.unparse(node.func.value).lower()
            ):
                continue
            traceback = node.func.attr == "exception" or any(
                k.arg == "exc_info"
                and not (isinstance(k.value, ast.Constant) and not k.value.value)
                for k in node.keywords
            )
            given = [*node.args, *(k.value for k in node.keywords)]
            if traceback or (handler.name and any(_raw(a, handler.name) for a in given)):
                found.append(node.lineno)
    return found


def test_the_source_scan_finds_each_unsafe_form() -> None:
    bad = (
        "try:\n    pass\nexcept SQLAlchemyError as exc:\n"
        "    log.warning('a %s', exc)\n"
        "    log.warning('b %s', str(exc))\n"
        "    log.warning(f'c {exc}')\n"
        "    log.warning('d', exc_info=True)\n"
        "    log.exception('e')\n"
        "    log.warning('f', error=exc)\n"
        "    log.warning('g %s', exc.orig)\n"
        "except Exception as err:\n"
        "    logger.error('h %s', repr(err))\n"
    )
    assert unsafe_log_calls(bad) == [4, 5, 6, 7, 8, 9, 10, 12]
    good = (
        "try:\n    pass\nexcept SQLAlchemyError as exc:\n"
        "    log.warning('a %s', error_summary(exc))\n"
        "    log.warning('b %s', type(exc).__name__)\n"
        "    log.warning('c', exc_info=False)\n"
        "except SignatureError as exc:\n"
        "    log.warning('d %s', exc)\n"
    )
    assert unsafe_log_calls(good) == []


def test_no_handler_logs_a_database_error_s_text_or_traceback() -> None:
    found = [
        f"{path.relative_to(SRC.parent)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in unsafe_log_calls(path.read_text(encoding="utf-8"))
    ]
    assert not found, "log error_summary(exc) (cloudoptics.platform.logs) instead:\n" + "\n".join(
        found
    )
