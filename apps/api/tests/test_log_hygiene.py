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
import base64
import contextlib
import copy
import errno
import functools
import gc
import inspect
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import uuid
import warnings
import weakref
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import procrastinate
import pytest
import structlog
from conftest import ADMIN_URL, _with_db
from fastapi import APIRouter
from fastapi.routing import APIRoute
from httpx import AsyncClient
from procrastinate import testing
from psycopg import sql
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
SUMMARY = "IntegrityError (UniqueViolation, SQLSTATE 23505, constraint app_user_email_key)"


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


#: A migration over customer data that fails: a unique index over a column holding one
#: address twice. PostgreSQL's DETAIL names the address (review round 1, S2).
FAILING_MIGRATION = """
from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute("CREATE TABLE log_hygiene_people (id int, email text)")
    op.execute("INSERT INTO log_hygiene_people VALUES (1, '{email}'), (2, '{email}')")
    op.execute("CREATE UNIQUE INDEX log_hygiene_people_email_key ON log_hygiene_people (email)")
"""


def test_the_migrate_job_prints_no_row_values(database, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """The deploy's migrate job runs ``alembic upgrade head`` (infra/digitalocean/app.yaml), and
    CI runs it in public logs: a failed migration's traceback goes through ``env.py``, which
    installs the rules. ``hide_parameters`` hides bound parameters, not PostgreSQL's DETAIL."""
    scripts = tmp_path / "migrations"
    (scripts / "versions").mkdir(parents=True)
    env = (API / "migrations" / "env.py").read_text(encoding="utf-8")
    (scripts / "env.py").write_text(env, encoding="utf-8")
    (scripts / "versions" / "0001_people.py").write_text(
        FAILING_MIGRATION.format(email=EMAIL), encoding="utf-8"
    )
    name = f"log_hygiene_{secrets.token_hex(4)}"
    url = _with_db(ADMIN_URL, name).replace("postgresql://", "postgresql+psycopg://")
    ini = tmp_path / "alembic.ini"
    ini.write_text(
        f"[alembic]\nscript_location = {scripts.as_posix()}\npath_separator = os\n"
        f"sqlalchemy.url = {url}\n",
        encoding="utf-8",
    )
    import psycopg

    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            done = subprocess.run(  # noqa: S603 - alembic on a throwaway database
                [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        finally:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
    said = done.stdout + done.stderr
    assert done.returncode != 0, said
    assert not leaked(said), said
    assert "UniqueViolation (SQLSTATE 23505, constraint log_hygiene_people_email_key)" in said, said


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


class PlantedError(Exception):
    """An exception whose text is the planted values."""


def test_a_handler_s_own_failure_is_printed_without_the_values(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """Review round 2, S5: a log call whose format string does not match its arguments, made
    while an exception is handled. ``logging.Handler.handleError`` prints the failure's
    traceback, whose context is the handled exception, and the call's message and arguments."""
    from cloudoptics.platform import logs

    monkeypatch.setattr(logging, "raiseExceptions", True)  # Python's default
    logs.install()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    log = logging.getLogger("cloudoptics.log_hygiene.broken")
    monkeypatch.setattr(log, "propagate", False)  # pytest's own handler raises instead
    log.addHandler(handler)

    def broken_call() -> str:
        try:
            raise PlantedError(f"{EMAIL} {TOKEN}")
        except PlantedError:
            log.warning("failed: %s %s", EMAIL)  # one argument for two places
        return capsys.readouterr().err + stream.getvalue()

    try:
        said = broken_call()
        monkeypatch.setattr(logging, "raiseExceptions", False)  # as Python's: nothing printed
        quiet = broken_call()
    finally:
        log.removeHandler(handler)
    assert not leaked(said), said
    assert "--- Logging error ---" in said and "TypeError" in said and "PlantedError" in said, said
    assert "test_log_hygiene.py" in said, said  # where the call was made
    assert quiet == "", quiet


def test_an_exception_in_a_finaliser_is_printed_without_its_values(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """Review round 2, S5: an exception in ``__del__`` or a finaliser goes to
    ``sys.unraisablehook``; Python's prints the object's repr (a callback's repr holds its
    arguments) and the full traceback."""
    from cloudoptics.platform import logs

    monkeypatch.setattr(sys, "unraisablehook", sys.__unraisablehook__)
    logs.install()

    class Dropped:
        def __del__(self) -> None:
            raise PlantedError(f"{EMAIL} {TOKEN}")

    class Watched:
        """Its weak reference's callback fails when it goes."""

    def fails(value: str, _ref: object) -> None:
        raise PlantedError(value)

    dropped = Dropped()
    del dropped
    watched = Watched()
    watch = weakref.ref(watched, functools.partial(fails, EMAIL))
    del watched
    gc.collect()
    # A message naming the object itself, as Python 3.14's do ("... weakref callback %R").
    sys.unraisablehook(
        SimpleNamespace(  # type: ignore[arg-type]
            exc_type=PlantedError,
            exc_value=PlantedError(TOKEN),
            exc_traceback=None,
            err_msg=f"Exception ignored while calling weakref callback {EMAIL!r}",
            object=None,
        )
    )
    said = capsys.readouterr().err
    assert not leaked(said), said
    assert "Exception ignored in: " in said and "Dropped.__del__" in said, said
    assert "Exception ignored in: partial" in said, said  # the callback's type, not its repr
    assert said.splitlines().count("PlantedError") == 3, said  # each one's summary
    assert watch() is None


def test_the_unraisable_hook_names_an_object_only_by_its_code(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """Nits round, R2-N1: the object an unraisable exception came from is named by its own
    qualified name only when it is a function, a type, a generator or a coroutine (a name our
    code or a library set), and only when that has a name's shape; anything else by its type.
    An object that fails on any attribute (with data in the failure) or answers any attribute
    with data reveals nothing, and the hook itself never fails: Python would print that
    failure with its text."""
    from cloudoptics.platform import logs

    monkeypatch.setattr(sys, "unraisablehook", sys.__unraisablehook__)
    logs.install()
    person = "JaneLeakprobeSmith"  # a name's shape, and a person's

    class Watched:
        """Its weak reference's callback fails when it goes."""

    class Failing:
        """A callback that fails, as does reading any attribute it lacks, with data."""

        def __call__(self, _ref: object) -> None:
            raise PlantedError("callback failed")

        def __getattr__(self, name: str) -> Any:
            raise PlantedError(f"{EMAIL} {TOKEN}")

    class Answering:
        """A callback that fails, and answers any attribute it lacks with a person's name."""

        def __call__(self, _ref: object) -> None:
            raise PlantedError("callback failed")

        def __getattr__(self, name: str) -> Any:
            return person

    def renamed(_ref: object) -> None:
        raise PlantedError("callback failed")

    renamed.__qualname__ = f"notify {EMAIL}"  # code can set any text here
    watches = []
    for callback in (Failing(), Answering(), renamed):
        watched = Watched()
        watches.append(weakref.ref(watched, callback))
        del watched
    gc.collect()
    # The hook's own failure (here a traceback that cannot be read) is not passed on.
    sys.unraisablehook(
        SimpleNamespace(  # type: ignore[arg-type]
            exc_type=PlantedError,
            exc_value=PlantedError(TOKEN),
            exc_traceback=Failing(),
            err_msg=None,
            object=None,
        )
    )
    said = capsys.readouterr().err
    assert not leaked(said) and person not in said, said
    lines = said.splitlines()
    assert "Exception ignored in: " + Failing.__qualname__ in lines, said
    assert "Exception ignored in: " + Answering.__qualname__ in lines, said
    assert "Exception ignored in: function" in lines, said
    assert lines.count("PlantedError") == 3, said
    assert lines[-1] == f"Exception ignored: {logs.WITHHELD}", said
    assert [w() for w in watches] == [None, None, None]


def test_an_exception_in_a_thread_is_printed_without_its_values(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """Review round 2, S5: Python's ``threading.excepthook`` prints a thread's exception with
    its text (it does not go through ``sys.excepthook``)."""
    from cloudoptics.platform import logs

    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    logs.install()

    def fails() -> None:
        raise PlantedError(f"{EMAIL} {TOKEN}")

    def leaves() -> None:
        raise SystemExit(TOKEN)  # a thread that exits is not an error (Python's rule)

    for target, name in ((fails, "log-hygiene-fails"), (leaves, "log-hygiene-leaves")):
        thread = threading.Thread(target=target, name=name)
        thread.start()
        thread.join()
    said = capsys.readouterr().err
    assert not leaked(said), said
    assert "Exception in thread log-hygiene-fails:" in said and "PlantedError" in said, said
    assert "log-hygiene-leaves" not in said, said


async def test_text_made_from_an_exception_is_replaced_by_its_summary(
    app, database, caplog
) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N4: records a library builds itself (``logging.makeLogRecord`` sets the
    fields after the factory ran, as QueueHandler and socket listeners do), an exception inside
    a list, and text already made from the exception being handled (``str(exc)``, an f-string,
    ``%r``): each is logged as the exception's summary."""
    error = unique_violation(database["owner"])
    built = logging.makeLogRecord(
        {
            "name": "cloudoptics.log_hygiene",
            "levelno": logging.ERROR,
            "levelname": "ERROR",
            "msg": "not saved: %s",
            "args": (error,),
            "exc_info": (type(error), error, error.__traceback__),
        }
    )
    # The exception as the message itself, set after the factory ran.
    alone = logging.makeLogRecord({"name": "cloudoptics.log_hygiene", "msg": error})
    lines = [logging.Formatter("%(message)s").format(record) for record in (built, alone)]
    log = logging.getLogger("cloudoptics.log_hygiene")
    with caplog.at_level(logging.INFO, logger="cloudoptics.log_hygiene"):
        log.warning("not saved: %s", [error])
        try:
            raise error
        except IntegrityError as exc:
            log.warning("not saved: %s", str(exc))
            log.warning(f"not saved: {exc}")
            log.warning("not saved: %r", exc)
        # Text made from the cause of the exception being handled.
        try:
            try:
                raise error
            except IntegrityError as inner:
                raise RuntimeError("not saved") from inner
        except RuntimeError as exc:
            log.warning("because: " + str(exc.__cause__))
        # Review round 2, N14: text made from the context of the exception being handled (an
        # exception raised in another's handler), and from a member of a group.
        try:
            try:
                raise error
            except IntegrityError:
                raise RuntimeError("not saved")  # noqa: B904 - the context is the point
        except RuntimeError as exc:
            log.warning("during: " + str(exc.__context__))
        try:
            raise ExceptionGroup("not saved", [error])
        except ExceptionGroup as group:
            log.warning("first: " + str(group.exceptions[0]))
    said = "\n".join(lines) + "\n" + formatted(caplog.records)
    assert not leaked(said), said
    # The built record's line and traceback, the record with the exception as its message,
    # and 7 lines.
    assert said.count(SUMMARY) >= 10, said


async def test_a_warning_or_an_info_with_a_traceback_is_made_safe(app, database, caplog) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N5: Procrastinate logs a job to retry at INFO with its traceback, and h11
    an invalid request at WARNING with ``exc_info``: every level gets the safe traceback."""
    error = unique_violation(database["owner"])
    log = logging.getLogger("cloudoptics.log_hygiene")
    with caplog.at_level(logging.DEBUG, logger="cloudoptics.log_hygiene"):
        log.info("retrying", exc_info=error)
        log.warning("refused", exc_info=(type(error), error, error.__traceback__))
    said = formatted(caplog.records)
    assert not leaked(said), said
    # Each record: its traceback (the cause's and its own) ending in the summary.
    assert said.count(SUMMARY) == 2 and said.count("Traceback (most recent call last)") >= 2


class Unreadable(Mapping[str, str]):
    """Arguments whose reading fails part way: the record cannot be made safe."""

    def __getitem__(self, key: str) -> str:
        return EMAIL

    def __len__(self) -> int:
        return 1

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError(TOKEN)


async def test_a_record_that_cannot_be_made_safe_says_so(app, caplog) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N5: when making a record safe fails, it keeps nothing of the original
    and says so, and the caller's log call does not fail."""
    from cloudoptics.platform.logs import WITHHELD

    log = logging.getLogger("cloudoptics.log_hygiene")
    with caplog.at_level(logging.WARNING, logger="cloudoptics.log_hygiene"):
        log.warning("held %(email)s", Unreadable())
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert WITHHELD in said
    # A formatter may read the arguments itself (uvicorn's does): none are kept.
    assert [(record.msg, record.args) for record in caplog.records] == [(WITHHELD, ())]
    # Arguments set after the record was built (``logging.makeLogRecord``): the message is
    # withheld when it is made.
    late = logging.makeLogRecord({"msg": "held %(email)s", "args": Unreadable()})
    assert late.getMessage() == WITHHELD


async def test_a_structlog_field_holding_an_exception_is_its_summary(app, database, capsys) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N4: an exception inside a field's dict or list, and an event made from
    the exception being handled."""
    error = unique_violation(database["owner"])
    log = structlog.get_logger("log_hygiene")
    log.warning("log_hygiene.nested", detail={"error": error, "all": [error]})
    try:
        raise error
    except IntegrityError as exc:
        log.warning(f"log_hygiene.made {exc}")
    said = capsys.readouterr().out
    assert not leaked(said), said
    assert said.count(SUMMARY) >= 3, said


async def test_asyncio_s_unretrieved_task_error_shows_its_summary(app, caplog) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, S3: asyncio logs "Task exception was never retrieved" with the task's
    repr, which holds ``exception=<repr>`` (CPython ``asyncio/base_futures.py``)."""

    async def fails() -> None:
        raise ValueError(f"{EMAIL} {TOKEN}")

    loop = asyncio.get_running_loop()
    task = loop.create_task(fails())
    while not task.done():
        await asyncio.sleep(0.01)
    with caplog.at_level(logging.DEBUG, logger="asyncio"):
        loop.call_exception_handler(
            {
                "message": "Task exception was never retrieved",
                "exception": task.exception(),
                "future": task,
            }
        )
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert "Task exception was never retrieved" in said and "ValueError" in said


async def test_a_worker_s_failed_side_task_shows_its_summary(app, caplog, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, S3: Procrastinate 3.12.0 formats the exception into the message itself
    (``worker.py`` "Side task ... failed with exception: {exc}", ``utils.py`` "{name} error:
    {error!r}"). A real worker whose periodic deferrer fails."""
    from procrastinate import worker as procrastinate_worker

    async def deferrer(_self: object) -> None:
        raise ValueError(f"{EMAIL} {TOKEN}")

    monkeypatch.setattr(procrastinate_worker.Worker, "_periodic_deferrer", deferrer)
    queue = procrastinate.App(connector=testing.InMemoryConnector())
    async with queue.open_async():
        with caplog.at_level(logging.DEBUG, logger="procrastinate"):
            await asyncio.wait_for(
                queue.run_worker_async(
                    queues=["log_hygiene"], install_signal_handlers=False, listen_notify=False
                ),
                timeout=30,
            )
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert "Side task deferrer failed with exception: ValueError, stopping worker" in said, said
    assert "deferrer error: ValueError" in said, said


def test_a_warning_is_logged_without_its_text(app, caplog) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N3: Python prints a warning's text straight to stderr; a serialisation
    warning can quote an input. Warnings go to the log (``py.warnings``) as their category and
    where they were raised."""
    from cloudoptics.platform import logs

    with warnings.catch_warnings():
        warnings.simplefilter("always")
        logs.install()
        with caplog.at_level(logging.WARNING, logger="py.warnings"):
            warnings.warn(f"input {EMAIL} not serialised", UserWarning, stacklevel=1)
    said = formatted(caplog.records)
    assert not leaked(said), said
    assert "UserWarning" in said and "test_log_hygiene.py" in said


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
        # the app's own lines (an exception handler that answers the 500 itself logs there)
        ("", DefaultFormatter(formats["default"]["fmt"], use_colors=False)),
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
async def served(asgi: Any, **options: Any) -> AsyncIterator[tuple[str, io.StringIO]]:
    """``asgi`` on a real uvicorn server on a free local port (with uvicorn's ``options``): its
    base URL and what uvicorn's handlers wrote."""
    import uvicorn

    config = uvicorn.Config(
        asgi, host="127.0.0.1", port=0, lifespan="off", log_level="info", **options
    )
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
    # Whoever logs the failure (uvicorn's "Exception in ASGI application", or an app handler
    # that answers the 500 itself, as #238 adds) names its type and SQLSTATE.
    assert "IntegrityError" in said and "SQLSTATE 23505" in said, said
    assert '"GET /v1/log-hygiene/failing?[query hidden] HTTP/1.1" 500' in said
    assert '"GET /healthz?[query hidden] HTTP/1.1" 200' in said


def test_the_image_serves_no_websockets(app) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N2: uvicorn logs a WebSocket handshake with its query string
    (``websockets_impl.py``); the app has no WebSocket route, so the image turns them off."""
    from fastapi.routing import APIWebSocketRoute
    from starlette.routing import WebSocketRoute

    def routes(found: list[Any]) -> list[Any]:
        out: list[Any] = []
        for route in found:
            out.append(route)
            if (inner := getattr(route, "original_router", None)) is not None:
                out += routes(inner.routes)
        return out

    assert not [r for r in routes(app.routes) if isinstance(r, WebSocketRoute | APIWebSocketRoute)]
    dockerfile = (API / "Dockerfile").read_text(encoding="utf-8")
    [command] = re.findall(r"^CMD (\[.*\])$", dockerfile, flags=re.M)
    argv = ast.literal_eval(command)
    assert argv[0] == "uvicorn" and argv[argv.index("--ws") + 1] == "none", argv


async def test_an_upgrade_request_logs_only_its_access_line(app) -> None:  # type: ignore[no-untyped-def]
    """Review round 2, N13: with ``--ws none`` (test above), uvicorn warns "Unsupported upgrade
    request." and "No supported WebSocket library detected..." for any request with an
    ``Upgrade`` header, which anyone can send, and the second misleads. The rules make both
    fixed lines DEBUG; the access line records the request, without its query."""
    from cloudoptics.main import create_app

    api = create_app()  # the process the image runs
    async with served(api, ws="none") as (base, output):
        host, port = base.removeprefix("http://").split(":")
        reader, writer = await asyncio.open_connection(host, int(port))
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        writer.write(
            (
                f"GET /healthz?invite={TOKEN} HTTP/1.1\r\nHost: {host}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        answer = await asyncio.wait_for(reader.readline(), timeout=30)
        writer.close()
        await writer.wait_closed()
    said = output.getvalue()
    assert answer.startswith(b"HTTP/1.1 200"), answer
    assert not leaked(said), said
    assert "upgrade request" not in said and "WebSocket library" not in said, said
    assert '"GET /healthz?[query hidden] HTTP/1.1" 200' in said, said
    # With uvicorn at DEBUG (``--log-level debug``), the two lines are kept, at DEBUG.
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    error_log = logging.getLogger("uvicorn.error")
    level = error_log.level
    error_log.addHandler(handler)
    error_log.setLevel(logging.DEBUG)
    try:
        error_log.warning("Unsupported upgrade request.")
        error_log.warning("Unsupported upgrade request, and more.")  # not uvicorn's line
    finally:
        error_log.removeHandler(handler)
        error_log.setLevel(level)
    assert stream.getvalue().splitlines() == [
        "DEBUG Unsupported upgrade request.",
        "WARNING Unsupported upgrade request, and more.",
    ]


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
PERSONAL = re.compile(
    r"email|name|address|phone|token|secret|password|subject|body|message"
    r"|code|pin|otp|birth|dob|postcode|zip"
)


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


def test_the_api_makes_its_logs_safe_when_it_is_created(app) -> None:  # type: ignore[no-untyped-def]
    """``create_app`` installs the rules itself. The suite's migrations (``conftest`` runs
    ``migrations/env.py`` in this process) install them too, so they are taken away first."""
    from cloudoptics.main import create_app

    before = logging.getLogRecordFactory(), sys.excepthook
    logging.setLogRecordFactory(logging.LogRecord)
    sys.excepthook = sys.__excepthook__
    try:
        create_app()
        seen = logging.getLogRecordFactory(), sys.excepthook
    finally:
        logging.setLogRecordFactory(before[0])
        sys.excepthook = before[1]
    assert getattr(seen[0], "__name__", "") == "SafeLogRecord"
    assert seen[1] is not sys.__excepthook__


def test_every_test_runs_under_the_log_rules() -> None:
    """Review round 2, N15: ``conftest`` installs the rules for the whole session, so a test's
    result does not depend on which test ran first. Checked in a fresh pytest process running
    only this test, where no fixture (``app``, ``database``) has installed them."""
    if os.environ.get("CLOUDOPTICS_LOG_RULES_ALONE") == "1":
        assert getattr(logging.getLogRecordFactory(), "__name__", "") == "SafeLogRecord"
        return
    alone = f"{Path(__file__).name}::test_every_test_runs_under_the_log_rules"
    done = subprocess.run(  # noqa: S603 - this test, alone, in a fresh pytest
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-W", "ignore", alone],
        cwd=Path(__file__).parent,
        env={**os.environ, "CLOUDOPTICS_LOG_RULES_ALONE": "1"},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-2000:]  # pytest exits 5 when nothing ran


def test_each_console_tool_makes_its_logs_safe() -> None:
    """Review round 1, N8: ``python -m cloudoptics.connectors.reencrypt`` runs in the worker
    console on production data (RB-20); the perf tools run in public CI."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        runs = any(isinstance(n, ast.If) and "__main__" in ast.unparse(n.test) for n in tree.body)
        installs = any(
            isinstance(n, ast.Call) and ast.unparse(n.func) == "logs.install"
            for n in ast.walk(tree)
        )
        if runs and not installs:
            found.append(str(path.relative_to(SRC)))
    assert not found, found


# --- 7. what an operator acts on stays in the log (review round 1, S1) --------------------------


def refused_settings() -> Any:
    """Staging settings with no broker role: the API and the worker refuse to start."""
    from cloudoptics.platform.settings import Settings

    return Settings(
        environment="staging",  # type: ignore[arg-type]
        auth_mode="oidc",
        jobs_mode="queue",
        local_data_key=base64.b64encode(secrets.token_bytes(32)).decode(),
    )


async def test_a_refused_start_up_names_the_setting_to_fix(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """A deploy that fails its health check says which setting to fix (RB-18); the refusal
    holds setting names only (``Settings.require_aws_connection_settings``)."""
    from cloudoptics import worker

    monkeypatch.setattr(worker, "get_settings", refused_settings)
    with pytest.raises(RuntimeError) as caught:
        await worker.main()
    sys.excepthook(caught.type, caught.value, caught.tb)  # what the process prints as it ends
    said = capsys.readouterr().err
    assert "refusing to start in staging: CLOUDOPTICS_CLOUDOPTICS_PRINCIPAL_ARN is not set" in said


def test_a_refused_setting_names_the_setting_to_fix(monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """The settings' own checks refuse a start-up too (``Settings._guard_production``, a value
    out of range): the log names each setting in our words or pydantic's, never its value."""
    from cloudoptics.platform import settings

    def refused() -> str:
        settings.get_settings.cache_clear()
        try:
            with pytest.raises(RuntimeError) as caught:
                settings.get_settings()
        finally:
            settings.get_settings.cache_clear()
        sys.excepthook(caught.type, caught.value, caught.tb)  # what the process prints
        said = capsys.readouterr().err
        assert not leaked(said), said
        assert "StartupRefusedError: settings refused: " in said, said
        return said

    monkeypatch.setenv("CLOUDOPTICS_ENVIRONMENT", "staging")
    monkeypatch.setenv("CLOUDOPTICS_AUTH_MODE", "dev")
    monkeypatch.setenv("CLOUDOPTICS_DATABASE_URL", f"postgresql://cloudoptics:{TOKEN}@db/x")
    monkeypatch.setenv("CLOUDOPTICS_WORKER_CONCURRENCY", "0")
    monkeypatch.setenv("CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_IPS", EMAIL)
    said = refused()
    assert "CLOUDOPTICS_WORKER_CONCURRENCY: Input should be greater than or equal to 1" in said
    assert "CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_IPS: billing_stripe_webhook_ips must be" in said
    # Each setting valid by itself, refused together (a model validator names no field).
    monkeypatch.delenv("CLOUDOPTICS_WORKER_CONCURRENCY")
    monkeypatch.delenv("CLOUDOPTICS_BILLING_STRIPE_WEBHOOK_IPS")
    assert "settings refused: auth_mode=dev is not allowed in staging" in refused()


def test_a_refused_billing_catalogue_names_the_field_not_its_value() -> None:
    """Review round 2, N12: a refused catalogue ends the start-up (``Settings``'s billing
    check, RB-18). A value pasted into the wrong place (a key as a ``provider_ref``) would
    reach the deploy log, so each refusal names the price's position and the field only."""
    from cloudoptics.billing.catalogue import PLACEHOLDER_FILE, CatalogueError, parse

    base = json.loads(PLACEHOLDER_FILE.read_text(encoding="utf-8"))

    def refusal(index: int, field: str, value: Any) -> str:
        doc = copy.deepcopy(base)
        doc["prices"][index][field] = value
        with pytest.raises(CatalogueError) as caught:
            parse(json.dumps(doc))
        said = str(caught.value)
        assert not leaked(said), said
        return said

    for field in ("plan", "currency", "interval", "amount", "provider_ref"):
        assert refusal(0, field, TOKEN).startswith(f"prices[0].{field} "), field
    assert refusal(0, TOKEN, 1).startswith("prices[0] has unknown price fields")
    assert refusal(1, "amount", 1).startswith("prices[1].amount must be a decimal string")
    currency = base["prices"][0]["currency"]
    assert refusal(0, "amount", "1.00001") == "prices[0].amount is not a plain decimal string"
    assert refusal(0, "amount", "1.001") == (
        f"prices[0].amount has more digits than {currency}'s minor unit"
    )
    assert refusal(0, "amount", "0") == "prices[0].amount must be above zero"
    twin = base["prices"][0]["provider_ref"]
    said = refusal(1, "provider_ref", twin)
    assert said == "prices[1].provider_ref is used twice" and twin not in said


async def run_jobs(queue: procrastinate.App, caplog: pytest.LogCaptureFixture) -> str:
    """``queue``'s jobs run once by a real worker with the platform's deadline middleware, and
    what Procrastinate logged, as a handler writes it."""
    from cloudoptics.platform.jobs import deadline_middleware

    with caplog.at_level(logging.DEBUG, logger="procrastinate"):
        await queue.run_worker_async(
            wait=False,
            queues=["log_hygiene"],
            install_signal_handlers=False,
            worker_middleware=[deadline_middleware],
        )
    return formatted(caplog.records)


async def test_a_failed_job_names_aws_s_error_code_and_operation(app, caplog) -> None:  # type: ignore[no-untyped-def]
    """RB-20 and RB-28 act on AWS's code (``InvalidCiphertextException`` from KMS,
    ``ExpiredToken``); AWS's message can name a customer's account and role, so it stays out."""
    from botocore.exceptions import ClientError

    queue = procrastinate.App(connector=testing.InMemoryConnector())

    @queue.task(name="log_hygiene.decrypt", queue="log_hygiene")
    async def decrypt() -> None:
        message = f"arn:aws:iam::210987654321:role/{EMAIL} {TOKEN}"
        error = {"Code": "InvalidCiphertextException", "Message": message}
        raise ClientError({"Error": error}, "Decrypt")  # type: ignore[arg-type]

    async with queue.open_async():
        await decrypt.defer_async()
        said = await run_jobs(queue, caplog)
    assert not leaked(said) and "210987654321" not in said, said
    assert "ClientError (InvalidCiphertextException, Decrypt)" in said, said


async def test_a_job_past_its_deadline_names_the_task_and_the_seconds(
    app, caplog, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """RB-12 looks for ``<task> ran for more than <n> s and was stopped``."""
    from cloudoptics.platform import jobs as platform_jobs

    monkeypatch.setattr(platform_jobs, "TASK_TIMEOUTS", {"log_hygiene.slow": 0.05})
    queue = procrastinate.App(connector=testing.InMemoryConnector())

    @queue.task(name="log_hygiene.slow", queue="log_hygiene")
    async def slow() -> None:
        await asyncio.sleep(60)  # the deadline stops it long before

    async with queue.open_async():
        await slow.defer_async()
        said = await run_jobs(queue, caplog)
    assert "JobDeadlineError: log_hygiene.slow ran for more than 0.05 s and was stopped" in said, (
        said
    )


def test_a_job_line_shows_ids_periods_and_short_numbers_only() -> None:
    """Review round 1, N1: besides ids, a job line shows a period or a date, a list of ids and
    a short number given as text (up to 3 digits: an attempt, never a one-time code, a PIN or
    a postcode; review round 2, N11); any other value stays hidden (read it by the job's id)."""
    from cloudoptics.platform.logs import MAX_IDS, safe_call_string

    one, two = str(uuid.uuid4()), str(uuid.uuid4())
    shown = {"period": "2026-12", "day": "2026-12-31", "ids": [one, two], "attempt": "3"}
    hidden = {
        "email": EMAIL,
        "tag": "abc",
        "code": "1234",
        "mixed": [one, TOKEN],
        "map": {},
        "dated": f"2026-12 {EMAIL}",  # a period's start is not a period (review round 2, N14)
        "many": [one] * (MAX_IDS + 1),
    }
    job = {"task_name": "log_hygiene.mixed", "id": 7, "task_kwargs": {**shown, **hidden}}
    assert safe_call_string(job) == (
        f"log_hygiene.mixed[7](period='2026-12', day='2026-12-31', ids=['{one}', '{two}'], "
        "attempt='3', email=[hidden], tag=[hidden], code=[hidden], mixed=[hidden], "
        "map=[hidden], dated=[hidden], many=[hidden])"
    )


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


def test_aws_s_error_code_and_operation_are_named_when_they_have_aws_s_shape() -> None:
    """Review round 1, S1: the code and the operation are AWS's fixed vocabulary; the message
    can hold a customer's account and role names."""
    from botocore.exceptions import ClientError

    from cloudoptics.platform.logs import error_summary

    def client_error(code: str, operation: str = "Decrypt") -> ClientError:
        answer = {"Error": {"Code": code, "Message": f"{EMAIL} {TOKEN}"}}
        return ClientError(answer, operation)  # type: ignore[arg-type]

    assert error_summary(client_error("ExpiredToken", "AssumeRole")) == (
        "ClientError (ExpiredToken, AssumeRole)"
    )
    assert error_summary(client_error("404", "HeadObject")) == "ClientError (404, HeadObject)"
    assert error_summary(client_error("Client.UnauthorizedOperation")) == (
        "ClientError (Client.UnauthorizedOperation, Decrypt)"
    )
    # Not AWS's shape: an account id, a value with spaces, an operation that is not a name.
    assert error_summary(client_error("210987654321")) == "ClientError (Decrypt)"
    assert error_summary(client_error(f"Denied {TOKEN}")) == "ClientError (Decrypt)"
    assert error_summary(client_error("ExpiredToken", f"Decrypt {EMAIL}")) == (
        "ClientError (ExpiredToken)"
    )
    assert error_summary(ClientError({}, "Decrypt")) == "ClientError (Decrypt)"


def test_a_driver_error_raised_without_sqlalchemy_is_summarised(database) -> None:  # type: ignore[no-untyped-def]
    """Review round 1, N5: psycopg used directly (the console tools, the runbook snippets)."""
    import psycopg

    from cloudoptics.platform.logs import error_summary

    add = "INSERT INTO app_user (id, email, auth_subject) VALUES (gen_random_uuid(), %s, %s)"
    url = database["owner"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url) as conn:
        conn.execute(add, (EMAIL, f"{TOKEN}-1"))
        with pytest.raises(psycopg.errors.UniqueViolation) as caught:
            conn.execute(add, (EMAIL, f"{TOKEN}-2"))
        conn.rollback()
    assert EMAIL in str(caught.value)
    assert error_summary(caught.value) == (
        "UniqueViolation (SQLSTATE 23505, constraint app_user_email_key)"
    )


#: The exceptions whose message is logged (``logs.OwnWords``), with why it is safe.
OWN_WORDS = {
    "RolesAnywhereError": "our words, an HTTP status and AWS's error message about our own "
    "certificate and role (connectors/rolesanywhere.py); RB-20 and RB-34 act on them",
    "StaleAlertNotSentError": "a date and 'sent to nobody' (fx/stale.py); RB-27 quotes it",
    "SignatureError": "fixed reasons (billing/signatures.py); RB-26 quotes them",
    "ProviderError": "our words, an HTTP status and a type name (identity/auth.py)",
    "ProviderCredentialError": "ProviderError's: our words and an HTTP status",
    "TokenRefusedError": "four fixed reasons a token is refused (identity/auth.py)",
    "StartupRefusedError": "setting names, the environment, our broker role's name and our "
    "validators' or pydantic's words, no value; a refused billing catalogue names a price's "
    "position and field, no value (platform/settings.py, billing/catalogue.py); RB-18 acts on "
    "them",
    "JobDeadlineError": "a task name and seconds (platform/jobs.py); RB-12 quotes it",
}


def test_only_the_listed_exceptions_have_their_message_logged(app) -> None:  # type: ignore[no-untyped-def]
    from cloudoptics.billing.signatures import SignatureError
    from cloudoptics.connectors.rolesanywhere import RolesAnywhereError
    from cloudoptics.identity.auth import TokenRefusedError
    from cloudoptics.platform.jobs import get_job_app
    from cloudoptics.platform.logs import MAX_MESSAGE, OwnWords, error_summary, reason_text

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
    # At most MAX_MESSAGE characters of our own words (review round 1, N5).
    long = error_summary(RolesAnywhereError("x" * (MAX_MESSAGE + 100)))
    assert long == "RolesAnywhereError: " + "x" * MAX_MESSAGE
    # Review round 1, N6: each of our own reasons a token is refused stays distinct.
    said = error_summary(TokenRefusedError("user not found in WorkOS"))
    assert said == "TokenRefusedError: user not found in WorkOS"


# --- the source scan: no handler logs an error's text; database errors through the summary --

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


def _gives(node: ast.AST, name: str, *, bare: bool) -> bool:
    """``node`` hands the log line text made from the exception ``name`` (``str(exc)``,
    ``repr``, an f-string, ``%`` or ``.format``, one of its raw attributes) or, with ``bare``,
    the exception itself."""
    if isinstance(node, ast.Name):
        return bare and node.id == name
    if isinstance(node, ast.Attribute):
        return node.attr in RAW_ATTRIBUTES and _gives(node.value, name, bare=True)
    if isinstance(node, ast.Subscript):
        return _gives(node.value, name, bare=bare)
    if isinstance(node, ast.Call):
        func = node.func
        text = getattr(func, "id", None) in {"str", "repr", "format"} or (
            isinstance(func, ast.Attribute) and func.attr == "format"
        )
        given = [*node.args, *(k.value for k in node.keywords)]
        return text and any(_gives(a, name, bare=True) for a in given)
    if isinstance(node, ast.JoinedStr):
        return any(
            _gives(v.value, name, bare=True)
            for v in node.values
            if isinstance(v, ast.FormattedValue)
        )
    if isinstance(node, ast.BinOp):  # "%s" % exc
        return _gives(node.left, name, bare=True) or _gives(node.right, name, bare=True)
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return any(_gives(e, name, bare=bare) for e in node.elts)
    if isinstance(node, ast.Dict):
        return any(_gives(v, name, bare=bare) for v in node.values)
    return False


def unsafe_log_calls(source: str) -> list[int]:
    """Lines where a log call in an exception handler is handed text made from the exception
    (any handler: the record factory cannot tell that text from any other), or where a handler
    that can catch a database error logs the exception itself or its traceback (its line must
    be safe without the factory too)."""
    found = []
    for handler in ast.walk(ast.parse(source)):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        database = any(DB_CATCHES.match(t) for t in _caught(handler))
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
            name = handler.name
            text = bool(name) and any(_gives(a, name, bare=False) for a in given)
            bare = bool(name) and any(_gives(a, name, bare=True) for a in given)
            if text or (database and (traceback or bare)):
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
        "except ValueError as bad:\n"
        "    log.warning('i %s', str(bad))\n"
        "    log.warning(f'j {bad}')\n"
        "    log.warning('k %s' % bad)\n"
        "    log.warning('l {}'.format(bad))\n"
        "    log.warning('m', reason=bad.args[0])\n"
        "    log.warning('n %s', [str(bad)])\n"
    )
    assert unsafe_log_calls(bad) == [4, 5, 6, 7, 8, 9, 10, 12, 14, 15, 16, 17, 18, 19]
    good = (
        "try:\n    pass\nexcept SQLAlchemyError as exc:\n"
        "    log.warning('a %s', error_summary(exc))\n"
        "    log.warning('b %s', type(exc).__name__)\n"
        "    log.warning('c', exc_info=False)\n"
        "except SignatureError as exc:\n"
        "    log.warning('d %s', exc)\n"
        "    log.warning('e', exc_info=exc)\n"
        "    log.exception('f')\n"
        "    log.warning('g %s', reason_text(exc))\n"
    )
    assert unsafe_log_calls(good) == []


def test_no_handler_logs_an_error_s_text_or_a_database_error_s_traceback() -> None:
    found = [
        f"{path.relative_to(SRC.parent)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in unsafe_log_calls(path.read_text(encoding="utf-8"))
    ]
    assert not found, (
        "log the exception, or error_summary(exc) in a handler that can catch a database error "
        "(cloudoptics.platform.logs), not text made from it:\n" + "\n".join(found)
    )
