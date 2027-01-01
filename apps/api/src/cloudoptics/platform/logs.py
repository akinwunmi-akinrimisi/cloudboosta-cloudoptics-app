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
  never the message. The one exception is an ``OwnWords`` error, whose message is only our
  own words (the runbooks quote them); each is listed in the tests with why.
  ``reason_text(exc)`` gives such a message alone, for a line that quotes only the reason.
- ``install()``, run once by the API (``main.create_app``) and the worker (``worker.main``),
  makes every log record of the process safe, whoever logs it, uvicorn and Procrastinate
  included:

  - an exception passed as an argument (``log.warning("...: %s", exc)``), or as the message
    itself (``log.error(exc)``, as uvicorn logs a port it cannot bind), is logged as its
    ``error_summary``;
  - a traceback (``exc_info``, ``log.exception``) keeps its frames (file, line, function,
    code line) and each exception's ``error_summary``: no message, no notes, no local variables;
  - Procrastinate's job lines (``Starting job ...``, ``Job ... ended with status: Error``) show
    a job's arguments only when they are ids (a UUID, a number); any other value is hidden;
  - uvicorn's access log keeps the path and drops the query string;
  - structlog renders tracebacks the same way (its own default shows local variables when
    Rich is installed, as it is in development and CI), and an exception given as a field is
    logged as its ``error_summary``;
  - an uncaught exception (``sys.excepthook``) is printed the same way.

Sources (read 31 Dec 2026): SQLAlchemy 2.1 engine option ``hide_parameters`` and
``StatementError``; psycopg 3.3 ``psycopg.Error.sqlstate`` and ``Diagnostic.constraint_name``;
Python 3.13 ``logging.setLogRecordFactory`` and ``Formatter.format`` (a set ``exc_text`` is
used as the traceback); structlog 26.1.0 ``ConsoleRenderer(exception_formatter=...)``,
``RichTracebackFormatter.show_locals`` (default True) and ``ExceptionDictTransformer``
(``show_locals`` default True); Procrastinate 3.12.0 ``worker.py`` (``Starting job
{call_string}`` at INFO, the failed job's line with ``exc_info``) and ``jobs.py``
(``call_string`` is ``task_name[id](key=repr(value), ...)``); uvicorn 0.58.0
``protocols/utils.py`` ``get_path_with_query_string`` (the access log has the query string).
"""

from __future__ import annotations

import errno
import logging
import re
import sys
import traceback
from collections.abc import Mapping, MutableMapping
from types import TracebackType
from typing import Any, TextIO

import psycopg
import structlog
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
    ``OSError`` adds its errno's name (``OSError (EADDRINUSE)``).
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


def _safe_value(value: object) -> object:
    return error_summary(value) if isinstance(value, BaseException) else value


def _safe_args(args: Any) -> Any:
    if isinstance(args, Mapping):
        return {key: _safe_value(value) for key, value in args.items()}
    if isinstance(args, tuple):
        return tuple(_safe_value(value) for value in args)
    return args


def _no_query(args: Any) -> Any:
    """uvicorn's access record with the query string dropped from its path."""
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        path, query, _ = args[2].partition("?")
        if query:
            return (*args[:2], path + QUERY_HIDDEN, *args[3:])
    return args


def _shown(value: object) -> str:
    """A job argument as Procrastinate's ``call_string`` shows it, if it is an id."""
    if value is None or isinstance(value, bool | int):
        return repr(value)
    if isinstance(value, str) and _UUID.fullmatch(value):
        return repr(value)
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
    """Every log record of the process once ``install`` has run (module docstring)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        try:
            if isinstance(self.msg, BaseException):
                self.msg = error_summary(self.msg)
            self.args = _safe_args(self.args)
            if self.name == ACCESS_LOGGER:
                self.args = _no_query(self.args)
            if self.exc_info and self.exc_info[1] is not None:
                # Formatter.format uses exc_text when set, so no handler formats exc_info.
                self.exc_text = traceback_text(self.exc_info)
        except Exception:  # never fail the caller's log call; keep nothing unsafe
            self.args = ()
            self.exc_text = WITHHELD

    def getMessage(self) -> str:  # noqa: N802 - logging's own name
        message = super().getMessage()
        job = self.__dict__.get("job")  # Procrastinate's ``extra``, set after __init__
        if isinstance(job, Mapping):
            call = job.get("call_string")
            if isinstance(call, str) and call in message:
                try:
                    message = message.replace(call, safe_call_string(job))
                except Exception:
                    return WITHHELD
        return message


def _structlog_exceptions(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog: an exception given as a field is logged as its ``error_summary``."""
    for key, value in event_dict.items():
        if key != "exc_info" and isinstance(value, BaseException):
            event_dict[key] = error_summary(value)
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


def _excepthook(
    exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
) -> None:
    sys.stderr.write(traceback_text((exc_type, exc, tb)) + "\n")


def install() -> None:
    """Make every log line of this process safe (module docstring). Safe to call again."""
    logging.setLogRecordFactory(SafeLogRecord)
    structlog.configure(processors=structlog_processors())
    sys.excepthook = _excepthook
