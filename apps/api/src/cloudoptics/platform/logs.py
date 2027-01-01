"""What a log line may carry: ids, error types, SQLSTATEs and constraint names, never a
customer's personal data, a secret or an SQL parameter value (docs/06 NFR-OBS-01 and
FR-SEC-08, docs/10 T7, docs/11f §release checklist; OWASP Logging Cheat Sheet, "Data to
exclude").

An exception's text is not safe to log. A database error's text has the statement's bound
parameters (unless the engine hides them, ``platform/db.py``) and PostgreSQL's own words,
which can echo a value (``invalid input syntax for type integer: "<value>"``; a unique
violation's ``DETAIL: Key (email)=(<value>) already exists``). Other exceptions can hold
request data too (a validation error's input, a URL's query). So:

- ``error_summary(exc)`` is what a handler logs: the exception's class, and for a database
  error the driver's class, its SQLSTATE and the constraint's name (psycopg's ``Diagnostic``),
  for an AWS error AWS's code and the operation, never the message. Constraint names are our
  migrations' identifiers, not customer data, and diagnosis needs them (decided 1 Jan 2027).
  The one exception is an ``OwnWords`` error, whose message is only our own words (the
  runbooks quote them); each is listed in the tests with why.
  ``reason_text(exc)`` gives such a message alone, for a line that quotes only the reason.
- ``install()``, run once by the API (``main.create_app``), the worker (``worker.main``),
  the migrations (``migrations/env.py``) and each console tool, makes every log record of the
  process safe, whoever logs it, uvicorn, Procrastinate and asyncio included:

  - an exception passed as an argument (``log.warning("...: %s", exc)``), or as the message
    itself (``log.error(exc)``, as uvicorn logs a port it cannot bind), is logged as its
    ``error_summary``;
  - an exception inside a container argument is its ``error_summary`` too, and text a library
    made from the exception being handled or logged (``f"... {exc}"``, ``repr(task)`` holding
    ``exception=...``) has each ``str``/``repr`` of that exception's chain replaced by it;
  - a traceback (``exc_info``, ``log.exception``), at any level, keeps its frames (file, line,
    function, code line) and each exception's ``error_summary``: no message, no notes, no
    local variables. It is computed from ``exc_info`` whenever a formatter asks
    (``exc_text``), so a record built by ``logging.makeLogRecord`` or a formatter that clears
    the cache still gets it;
  - Procrastinate's job lines (``Starting job ...``, ``Job ... ended with status: Error``) show
    a job's arguments only when they are ids (a UUID, a number, a list of UUIDs), a period or
    a date, or a short number; any other value is hidden (read it by the job's id);
  - uvicorn's access log keeps the path and drops the query string;
  - structlog renders tracebacks the same way (its own default shows local variables when
    Rich is installed, as it is in development and CI), and an exception given as a field is
    logged as its ``error_summary``;
  - an uncaught exception (``sys.excepthook``), an exception in a thread
    (``threading.excepthook``), one Python cannot raise (in ``__del__`` or a finaliser,
    ``sys.unraisablehook``) and a handler's own failure (a format string that does not match
    its arguments, ``logging.Handler.handleError``) are printed the same way: no message, no
    object's repr, no log call's arguments;
  - a warning is logged (``py.warnings``) as its category and where it was raised, never its
    text (a serialisation warning can quote an input);
  - uvicorn's two fixed warnings about an upgrade request it does not serve ("Unsupported
    upgrade request." and "No supported WebSocket library detected...", which misleads: the
    image turns WebSockets off) are DEBUG: anyone can send an ``Upgrade`` header, and the
    access line records the request.

What this cannot do (review of PR #270, 1 Jan 2027): text made from an exception is found by
matching its whole ``str`` and ``repr``, so only part of that text (``str(exc)[:40]``, or
escaped), or an exception kept and logged later, outside its ``except`` block and without
``exc_info``, is not recognised. structlog's fields are made safe only at the top: text made
from an exception inside a dict or list field (``detail={"why": str(exc)}``) is printed. The
source scan (``tests/test_log_hygiene.py``) keeps our own handlers from doing any of these.
Three paths are not used and must stay so: a formatter or shipper
that emits a record's extra fields (Procrastinate's ``extra`` holds the raw job and
``exception=str(exc)``), asyncio's debug mode (``PYTHONASYNCIODEBUG``, ``-X dev``: it prints a
callback's arguments), and pickling records (``SocketHandler``: the handled exception travels
as ``_log_hygiene_handled``).

Sources (read 31 Dec 2026): SQLAlchemy 2.1 engine option ``hide_parameters`` and
``StatementError``; psycopg 3.3 ``psycopg.Error.sqlstate`` and ``Diagnostic.constraint_name``;
Python 3.13 ``logging.setLogRecordFactory`` and ``Formatter.format`` (a set ``exc_text`` is
used as the traceback); structlog 26.1.0 ``ConsoleRenderer(exception_formatter=...)``,
``RichTracebackFormatter.show_locals`` (default True) and ``ExceptionDictTransformer``
(``show_locals`` default True); Procrastinate 3.12.0 ``worker.py`` (``Starting job
{call_string}`` at INFO, the failed job's line with ``exc_info``) and ``jobs.py``
(``call_string`` is ``task_name[id](key=repr(value), ...)``); uvicorn 0.58.0
``protocols/utils.py`` ``get_path_with_query_string`` (the access log has the query string).
Read 1 Jan 2027: Python ``logging.makeLogRecord`` (fields set after the factory ran) and
``captureWarnings``; asyncio ``loop.call_exception_handler`` (context keys ``message``,
``exception``, ``future``, ``task``) and CPython 3.13 ``asyncio/base_futures.py``
(``exception={exc!r}`` in a task's repr); Procrastinate 3.12.0 ``worker.py`` ("Side task ...
failed with exception: {exc}") and ``utils.py`` ("{name} error: {error!r}"); botocore
``ClientError.response["Error"]["Code"]`` and ``operation_name``; Python
``logging.Handler.handleError`` and ``raiseExceptions``, ``sys.unraisablehook``
(``UnraisableHookArgs``) and ``threading.excepthook`` (``ExceptHookArgs``, ``SystemExit`` is
ignored); uvicorn 0.58.0 ``protocols/http/httptools_impl.py`` and ``h11_impl.py``
(``_unsupported_upgrade_warning``, logger ``uvicorn.error``).
"""

from __future__ import annotations

import contextlib
import errno
import logging
import re
import sys
import threading
import traceback
import warnings
from collections.abc import Mapping, MutableMapping
from types import (
    AsyncGeneratorType,
    BuiltinFunctionType,
    CoroutineType,
    FunctionType,
    GeneratorType,
    TracebackType,
)
from typing import Any, TextIO

import psycopg
import structlog
from botocore.exceptions import ClientError
from sqlalchemy.exc import StatementError

#: uvicorn's access logger: its record's arguments are (client, method, path with query,
#: HTTP version, status) (uvicorn 0.58.0, ``protocols/http/httptools_impl.py``).
ACCESS_LOGGER = "uvicorn.access"
#: What replaces a query string in the access log.
QUERY_HIDDEN = "?[query hidden]"
#: What replaces a job argument that is not an id.
VALUE_HIDDEN = "[hidden]"
#: What a record carries if making it safe failed: nothing of the original arguments.
WITHHELD = "(not shown: the log line could not be made safe)"
#: The longest exception chain and the most sub-exceptions of a group a summary shows.
MAX_CHAIN = 10
MAX_GROUP = 5
#: The longest ``OwnWords`` message logged.
MAX_MESSAGE = 500

_SQLSTATE = re.compile(r"[0-9A-Z]{5}")
#: A PostgreSQL identifier as our migrations name constraints (at most 63 bytes).
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: AWS's error code (``ExpiredToken``, ``Client.UnauthorizedOperation``, S3's ``404``) and an
#: API operation (``AssumeRole``): never an account id or a message.
_AWS_CODE = re.compile(r"[A-Za-z][A-Za-z0-9.]{0,63}|\d{3}")
_AWS_OPERATION = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}")
#: Job arguments shown besides ids: a period or a date, and a short number given as text (an
#: attempt; never long enough for a one-time code, a PIN or a postcode).
_PERIOD = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")
_SHORT_NUMBER = re.compile(r"\d{1,3}")
#: The most ids a job line shows in a list argument, and how deep a value is looked into.
MAX_IDS = 50
MAX_DEPTH = 4
#: Text of an exception shorter than this is not looked for in a message (too common).
MIN_TEXT = 4
#: A function's or a class's qualified name (``Dropped.__del__``, ``f.<locals>.g``).
_QUALNAME = re.compile(r"[A-Za-z_][\w.<>]{0,199}")
#: The objects whose own qualified name an unraisable exception's line shows: code names them
#: (none of these types can be subclassed, so the attribute is theirs); any other object is
#: named by its type. A class's name is read through ``type``'s own descriptor.
_NAMED_BY_CODE = (
    FunctionType,
    BuiltinFunctionType,
    GeneratorType,
    CoroutineType,
    AsyncGeneratorType,
)
_TYPE_QUALNAME = vars(type)["__qualname__"]
#: Words only: the ``err_msg`` Python gives an unraisable exception ("Exception ignored while
#: finalizing generator"). Python 3.14 can add an object's repr to it, which is not shown.
_WORDS = re.compile(r"[A-Za-z][A-Za-z ]{0,199}")
#: uvicorn's logger for what is not a request line, and its two fixed warnings about an
#: upgrade request it does not serve (0.58.0, ``_unsupported_upgrade_warning``): the first
#: whole, the start of the second (it goes on to name pip packages).
UVICORN_ERROR_LOGGER = "uvicorn.error"
UNSUPPORTED_UPGRADE = "Unsupported upgrade request."
NO_WEBSOCKET_LIBRARY = "No supported WebSocket library detected."
_CAUSE = "The above exception was the direct cause of the following exception:"
_CONTEXT = "During handling of the above exception, another exception occurred:"

ExcInfo = tuple[type[BaseException] | None, BaseException | None, TracebackType | None]


def _db_details(error: psycopg.Error) -> list[str]:
    """The SQLSTATE and the constraint's name of a database error, each only if it has the
    shape PostgreSQL gives it (anything else could be text from outside)."""
    out = []
    sqlstate = getattr(error, "sqlstate", None)
    if isinstance(sqlstate, str) and _SQLSTATE.fullmatch(sqlstate):
        out.append(f"SQLSTATE {sqlstate}")
    try:
        constraint = error.diag.constraint_name
    except Exception:  # a hand-made error, or a closed result: no diagnostic to read
        constraint = None
    if isinstance(constraint, str) and _IDENTIFIER.fullmatch(constraint):
        out.append(f"constraint {constraint}")
    return out


def _aws_details(error: ClientError) -> list[str]:
    """AWS's error code and the operation called, each only if it has AWS's shape (the message
    can name a customer's account and role; the code and the operation never do)."""
    out = []
    response = getattr(error, "response", None)
    answer = response.get("Error") if isinstance(response, Mapping) else None
    code = answer.get("Code") if isinstance(answer, Mapping) else None
    if isinstance(code, str) and _AWS_CODE.fullmatch(code):
        out.append(code)
    operation = getattr(error, "operation_name", None)
    if isinstance(operation, str) and _AWS_OPERATION.fullmatch(operation):
        out.append(operation)
    return out


class OwnWords:
    """Mixed into an exception whose message is only our own words and facts about our own
    systems (never a customer's data, a secret, or a value from a request or a row), because
    an operator acts on it: its message is logged after its type, on one line. Each one is
    listed, with why, in ``tests/test_log_hygiene.py`` (``OWN_WORDS``)."""


def _one_line(text: str) -> str:
    return _CONTROL.sub(" ", text)[:MAX_MESSAGE]


def error_summary(exc: BaseException) -> str:
    """What a failure is logged as: the exception's class and, for a database error, the
    driver's class, the SQLSTATE and the constraint's name, never the message:
    ``IntegrityError (UniqueViolation, SQLSTATE 23505, constraint app_user_email_key)``; an
    AWS error adds AWS's code and the operation (``ClientError (ExpiredToken, AssumeRole)``),
    an ``OSError`` its errno's name (``OSError (EADDRINUSE)``).
    An ``OwnWords`` exception adds its message: ``RolesAnywhereError: CreateSession failed``."""
    name = type(exc).__name__
    if isinstance(exc, OwnWords):
        return f"{name}: {_one_line(str(exc))}"
    details: list[str] = []
    if isinstance(exc, StatementError):
        orig = exc.orig
        if orig is not None:
            details.append(type(orig).__name__)
            if isinstance(orig, psycopg.Error):
                details.extend(_db_details(orig))
    elif isinstance(exc, psycopg.Error):
        details.extend(_db_details(exc))
    elif isinstance(exc, ClientError):
        details.extend(_aws_details(exc))
    elif isinstance(exc, OSError) and isinstance(exc.errno, int):
        details.append(errno.errorcode.get(exc.errno, f"errno {exc.errno}"))
    elif isinstance(exc, BaseExceptionGroup):
        inner = [error_summary(e) for e in exc.exceptions[:MAX_GROUP]]
        more = len(exc.exceptions) - len(inner)
        details.append("; ".join(inner) + (f"; {more} more" if more > 0 else ""))
    return f"{name} ({', '.join(details)})" if details else name


def reason_text(exc: BaseException) -> str:
    """A refusal's reason as a log line gives it: an ``OwnWords`` exception's message alone,
    on one line (``no signature matches``); any other exception, its ``error_summary``."""
    return _one_line(str(exc)) if isinstance(exc, OwnWords) else error_summary(exc)


def traceback_text(exc_info: ExcInfo) -> str:
    """A traceback as Python prints it (the cause first), with each exception's
    ``error_summary`` in place of its message, and no notes or local variables."""
    exc = exc_info[1]
    if exc is None:
        return "NoneType: None"
    chain: list[tuple[BaseException, str | None]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    how: str | None = None
    while current is not None and id(current) not in seen and len(chain) < MAX_CHAIN:
        seen.add(id(current))
        chain.append((current, how))
        if current.__cause__ is not None:
            current, how = current.__cause__, _CAUSE
        elif current.__context__ is not None and not current.__suppress_context__:
            current, how = current.__context__, _CONTEXT
        else:
            current = None
    parts: list[str] = []
    for item, link in reversed(chain):
        tb = exc_info[2] if item is exc else item.__traceback__
        frames = traceback.format_list(traceback.extract_tb(tb))
        if frames:
            parts.append("Traceback (most recent call last):\n")
            parts.extend(frames)
        parts.append(error_summary(item) + "\n")
        if link is not None:
            parts.append(f"\n{link}\n\n")
    return "".join(parts).rstrip("\n")


def _safe_value(value: object, depth: int = 0) -> object:
    """``value`` with each exception in it, down to ``MAX_DEPTH``, as its ``error_summary``."""
    if isinstance(value, BaseException):
        return error_summary(value)
    if depth >= MAX_DEPTH or isinstance(value, str | bytes):
        return value
    if isinstance(value, Mapping):
        return {key: _safe_value(v, depth + 1) for key, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return type(value)(_safe_value(v, depth + 1) for v in value)
    return value


def _safe_args(args: Any) -> Any:
    if isinstance(args, Mapping):
        return {key: _safe_value(value, 1) for key, value in args.items()}
    if isinstance(args, tuple):
        return tuple(_safe_value(value, 1) for value in args)
    return args


def _chain(*roots: BaseException | None) -> list[BaseException]:
    """The roots' exceptions with their causes, contexts and a group's members (bounded)."""
    found: list[BaseException] = []
    seen: set[int] = set()
    pending = [root for root in roots if root is not None]
    while pending and len(found) < 2 * MAX_CHAIN:
        exc = pending.pop(0)
        if id(exc) in seen:
            continue
        seen.add(id(exc))
        found.append(exc)
        pending += [e for e in (exc.__cause__, exc.__context__) if e is not None]
        if isinstance(exc, BaseExceptionGroup):
            pending += list(exc.exceptions[:MAX_GROUP])
    return found


def _scrubbed(text: str, exceptions: list[BaseException]) -> str:
    """``text`` with the ``repr`` and the ``str`` of each exception replaced by its summary: a
    library that formats the exception into its message (``f"... {exc}"``) says no more than
    the summary. An ``OwnWords`` message stays (it is ours)."""
    for exc in exceptions:
        summary = error_summary(exc)
        shown = [repr(exc)] if isinstance(exc, OwnWords) else [repr(exc), str(exc)]
        for piece in shown:
            if len(piece) >= MIN_TEXT and piece != summary and piece in text:
                text = text.replace(piece, summary)
    return text


def _exception_of(info: object) -> BaseException | None:
    if isinstance(info, BaseException):
        return info
    if isinstance(info, tuple) and len(info) == 3 and isinstance(info[1], BaseException):
        return info[1]
    return None


def _no_query(args: Any) -> Any:
    """uvicorn's access record with the query string dropped from its path."""
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        path, query, _ = args[2].partition("?")
        if query:
            return (*args[:2], path + QUERY_HIDDEN, *args[3:])
    return args


def _shown(value: object) -> str:
    """A job argument as Procrastinate's ``call_string`` shows it, if it is an id (a number, a
    UUID or a list of UUIDs), a period or a date, or a short number given as text."""
    if value is None or isinstance(value, bool | int):
        return repr(value)
    if isinstance(value, str) and any(
        shape.fullmatch(value) for shape in (_UUID, _PERIOD, _SHORT_NUMBER)
    ):
        return repr(value)
    if (
        isinstance(value, list | tuple)
        and 0 < len(value) <= MAX_IDS
        and all(isinstance(v, str) and _UUID.fullmatch(v) for v in value)
    ):
        return repr(list(value))
    return VALUE_HIDDEN


def safe_call_string(job: Mapping[str, Any]) -> str:
    """Procrastinate's ``call_string`` with every argument that is not an id hidden."""
    kwargs = job.get("task_kwargs")
    shown = (
        ", ".join(f"{key}={_shown(value)}" for key, value in kwargs.items())
        if isinstance(kwargs, Mapping)
        else VALUE_HIDDEN
    )
    return f"{job.get('task_name')}[{job.get('id')}]({shown})"


class SafeLogRecord(logging.LogRecord):
    """Every log record of the process once ``install`` has run (module docstring).

    Its fields are made safe when it is built (a formatter such as uvicorn's reads ``args``
    itself) and again when its message is made, since ``logging.makeLogRecord`` and
    Procrastinate's ``extra`` set fields after the factory ran."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The exception being handled where the log call is made: text made from it is
        # replaced in the message (``_scrubbed``).
        self._log_hygiene_handled = sys.exception()
        try:
            if isinstance(self.msg, BaseException):
                self.msg = error_summary(self.msg)
            self.args = _safe_args(self.args)
            if self.name == ACCESS_LOGGER:
                self.args = _no_query(self.args)
        except Exception:  # never fail the caller's log call; keep nothing unsafe
            self._withhold()

    def _withhold(self) -> None:
        self.msg = WITHHELD
        self.args = ()
        self._log_hygiene_withheld = True

    @property
    def exc_text(self) -> str | None:
        """The traceback a formatter prints (``Formatter.format`` uses this when it is set):
        always ``traceback_text`` of ``exc_info``, whatever was stored here."""
        info = self.__dict__.get("exc_info")
        if not info:
            return None
        if self.__dict__.get("_log_hygiene_withheld"):
            return WITHHELD
        cached = self.__dict__.get("_log_hygiene_exc_text")
        if cached is not None and cached[0] is info:
            return str(cached[1])
        exc = _exception_of(info)
        try:
            if exc is None:
                text = "NoneType: None" if isinstance(info, tuple) else WITHHELD
            else:
                tb = exc.__traceback__ if info is exc else info[2]
                text = traceback_text((type(exc), exc, tb))
        except Exception:
            text = WITHHELD
        self.__dict__["_log_hygiene_exc_text"] = (info, text)
        return text

    @exc_text.setter
    def exc_text(self, _value: str | None) -> None:
        """What a formatter caches here is not kept: the getter computes the safe text."""

    def getMessage(self) -> str:  # noqa: N802 - logging's own name
        try:
            msg: object = self.msg
            if isinstance(msg, BaseException):
                msg = error_summary(msg)
            args = _safe_args(self.args)
            if self.name == ACCESS_LOGGER:
                args = _no_query(args)
            handled = self.__dict__.get("_log_hygiene_handled")
            exceptions = _chain(_exception_of(self.__dict__.get("exc_info")), handled)
        except Exception:
            return WITHHELD
        message = str(msg)
        if args:
            message = message % args  # a wrong format string raises, as logging's own does
        try:
            job = self.__dict__.get("job")  # Procrastinate's ``extra``, set after __init__
            if isinstance(job, Mapping):
                call = job.get("call_string")
                if isinstance(call, str) and call in message:
                    message = message.replace(call, safe_call_string(job))
            return _scrubbed(message, exceptions) if exceptions else message
        except Exception:
            return WITHHELD


def _structlog_exceptions(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog: an exception given as a field, or inside one, is logged as its
    ``error_summary``, and text made from the exception being handled is replaced by it."""
    exceptions = _chain(_exception_of(event_dict.get("exc_info")), sys.exception())
    for key, value in event_dict.items():
        if key == "exc_info":
            continue
        safe = _safe_value(value)
        event_dict[key] = _scrubbed(safe, exceptions) if isinstance(safe, str) else safe
    return event_dict


def structlog_traceback(sio: TextIO, exc_info: ExcInfo) -> None:
    """structlog's ``ConsoleRenderer`` exception formatter: ``traceback_text``."""
    sio.write("\n" + traceback_text(exc_info))


def structlog_processors() -> list[Any]:
    """structlog's default processors (26.1.0, ``_config.py``) with exceptions made safe and
    tracebacks rendered by ``structlog_traceback``: no local variables, no messages."""
    return [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.dev.set_exc_info,
        structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S", utc=False),
        _structlog_exceptions,
        structlog.dev.ConsoleRenderer(colors=False, exception_formatter=structlog_traceback),
    ]


def _print(text: str) -> None:
    """Write ``text`` to stderr as Python's own printers do (nothing if there is none)."""
    if sys.stderr is not None:
        sys.stderr.write(text + "\n")


def _excepthook(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    _print(traceback_text((exc_type, exc, tb)))


def _handle_error(self: logging.Handler, record: logging.LogRecord) -> None:
    """``logging.Handler.handleError``: a handler failed (a format string that does not match
    its arguments). Python prints the failure's traceback, whose context is the exception being
    handled, and the log call's message and arguments; this prints ``traceback_text`` and where
    the call was made, and, like Python's, nothing when ``logging.raiseExceptions`` is off."""
    if not logging.raiseExceptions:
        return
    exc = sys.exception()
    info: ExcInfo = (type(exc), exc, exc.__traceback__) if exc is not None else (None, None, None)
    with contextlib.suppress(OSError):  # stderr is gone (Python's own ignores this too)
        _print(
            "--- Logging error ---\n"
            + traceback_text(info)
            + "\n"
            + _one_line(f"Logged from file {record.filename}, line {record.lineno}")
        )


def _object_name(obj: object) -> str:
    """How an unraisable exception's line names the object it came from: a function's, a
    class's, a generator's or a coroutine's qualified name, else its type's, each only with a
    name's shape. Nothing the object computes is read: a proxy's ``__getattr__`` could answer
    with data, or fail with it."""
    kind = type(obj)
    try:
        if issubclass(kind, _NAMED_BY_CODE):
            name = obj.__qualname__  # type: ignore[attr-defined]
        elif issubclass(kind, type):
            name = _TYPE_QUALNAME.__get__(obj)
        else:
            name = _TYPE_QUALNAME.__get__(kind)
        if isinstance(name, str) and _QUALNAME.fullmatch(name):
            return name
    except Exception:  # noqa: S110 - named by its type below
        pass
    name = _TYPE_QUALNAME.__get__(kind)
    return name if isinstance(name, str) and _QUALNAME.fullmatch(name) else "object"


def _unraisablehook(unraisable: sys.UnraisableHookArgs) -> None:
    """``sys.unraisablehook``: an exception Python cannot raise (in ``__del__``, a finaliser,
    a callback). Python prints the object's repr, which can hold its data (a callback's
    arguments); this prints the object's name (``_object_name``), Python's message if it is
    words only, and ``traceback_text``. It never fails itself: Python would print that failure
    with its text."""
    try:
        msg = unraisable.err_msg
        where = msg if isinstance(msg, str) and _WORDS.fullmatch(msg) else "Exception ignored in"
        if unraisable.object is not None:
            where += f": {_object_name(unraisable.object)}"
        info: ExcInfo = (unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback)
        text = where + "\n" + traceback_text(info)
    except Exception:
        text = f"Exception ignored: {WITHHELD}"
    with contextlib.suppress(Exception):
        _print(text)


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    """``threading.excepthook``: a thread's uncaught exception as ``traceback_text`` (Python's
    prints its text); ``SystemExit`` is ignored, as Python's does."""
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else threading.get_ident()
    traceback_ = traceback_text((args.exc_type, args.exc_value, args.exc_traceback))
    _print(_one_line(f"Exception in thread {name}:") + "\n" + traceback_)


class _UpgradeWarnings(logging.Filter):
    """On uvicorn's ``uvicorn.error`` logger: its two fixed upgrade warnings (module docstring)
    become DEBUG records, dropped unless that logger shows DEBUG."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.msg
        if (
            record.levelno == logging.WARNING
            and isinstance(msg, str)
            and (msg == UNSUPPORTED_UPGRADE or msg.startswith(NO_WEBSOCKET_LIBRARY))
        ):
            record.levelno, record.levelname = logging.DEBUG, "DEBUG"
            return logging.getLogger(record.name).isEnabledFor(logging.DEBUG)
        return True


_UPGRADE_WARNINGS = _UpgradeWarnings()


def _showwarning(
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    file: TextIO | None = None,
    line: str | None = None,
) -> None:
    """``warnings.showwarning``: the category and where, as a log record, never the text."""
    logging.getLogger("py.warnings").warning(
        "%s:%s: %s", filename, lineno, getattr(category, "__name__", "Warning")
    )


def install() -> None:
    """Make every log line of this process safe (module docstring). Safe to call again."""
    logging.setLogRecordFactory(SafeLogRecord)
    structlog.configure(processors=structlog_processors())
    sys.excepthook = _excepthook
    sys.unraisablehook = _unraisablehook
    threading.excepthook = _thread_excepthook
    logging.Handler.handleError = _handle_error  # type: ignore[method-assign]
    logging.captureWarnings(True)  # logging's bookkeeping, so captureWarnings(False) restores
    warnings.showwarning = _showwarning
    # uvicorn's logging configuration keeps a logger's filters; adding one twice adds it once.
    logging.getLogger(UVICORN_ERROR_LOGGER).addFilter(_UPGRADE_WARNINGS)
