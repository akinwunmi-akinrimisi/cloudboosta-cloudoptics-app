"""API process entry point."""

import asyncio
import json
import logging
import os
import re
import time
import traceback
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cloudoptics import __version__
from cloudoptics.analytics import partners as partner_routes
from cloudoptics.analytics import routes as analytics_routes
from cloudoptics.analytics import site as site_routes
from cloudoptics.anomalies import routes as anomaly_routes
from cloudoptics.audit import routes as audit_routes
from cloudoptics.billing import routes as billing_routes
from cloudoptics.budgets import routes as budget_routes
from cloudoptics.commitments import routes as commitment_routes
from cloudoptics.connectors import access as connector_access
from cloudoptics.connectors import handoff as connector_handoff
from cloudoptics.connectors import routes as connector_routes
from cloudoptics.costmap import arch_routes as costmap_arch_routes
from cloudoptics.costmap import cost_routes as costmap_cost_routes
from cloudoptics.costmap import deploy_routes as costmap_deploy_routes
from cloudoptics.costmap import diagram_routes as costmap_diagram_routes
from cloudoptics.costmap import group_routes as costmap_group_routes
from cloudoptics.costmap import review_routes as costmap_review_routes
from cloudoptics.costmap import routes as costmap_routes
from cloudoptics.credits import routes as credit_routes
from cloudoptics.exports import routes as export_routes
from cloudoptics.fx import routes as fx_routes
from cloudoptics.guardrails import routes as guardrail_routes
from cloudoptics.identity import dev as dev_routes
from cloudoptics.identity import invites as invite_routes
from cloudoptics.identity import routes as identity_routes
from cloudoptics.ingestion import routes as ingestion_routes
from cloudoptics.integrations.jira import routes as jira_routes
from cloudoptics.inventory import routes as inventory_routes
from cloudoptics.location import routes as location_routes
from cloudoptics.notifications import routes as notification_routes
from cloudoptics.platform.api import ApiProblem
from cloudoptics.platform.conditional import NotModified
from cloudoptics.platform.db import dispose_engines, get_probe_engine, too_many_connections
from cloudoptics.platform.jobs import JobQueueBusyError, get_job_app
from cloudoptics.platform.settings import get_settings
from cloudoptics.privacy import routes as privacy_routes
from cloudoptics.providers.azure import routes as azure_routes
from cloudoptics.providers.azure import signin_routes as azure_signin_routes
from cloudoptics.providers.digitalocean import routes as digitalocean_routes
from cloudoptics.providers.gcp import routes as gcp_routes
from cloudoptics.recommendations import routes as recommendation_routes
from cloudoptics.reporting import review_routes
from cloudoptics.reporting import routes as reporting_routes
from cloudoptics.support import routes as support_routes
from cloudoptics.trends import routes as trend_routes

PROBLEM_JSON = "application/problem+json"
#: What a request gets when a connection pool stayed full for its whole timeout (ADR-029 §4).
BUSY_TITLE = "The service is busy. Try again in a few seconds."
BUSY_RETRY_AFTER_S = 5
DATABASE_ERROR_TITLE = "Something went wrong on our side. Try again later."
READY_SQL = text("SELECT 1")
#: How long one /readyz answer is reused (ADR-029 §5): a flood of public /api/readyz calls
#: runs one query a second, so it cannot crowd out App Platform's own check.
READY_CACHE_S = 1.0

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the job queue once for the process and close it at shutdown (ADR-029 §7): every
    job a request queues reuses its small pool instead of opening one of its own. Inline jobs
    (local, tests, demo) need no queue."""
    try:
        if get_settings().jobs_mode != "queue":
            yield
            return
        async with get_job_app().open_async():
            yield
    finally:
        await dispose_engines()


@dataclass
class _Readiness:
    """The last /readyz answer and the lock that lets one check run at a time."""

    at: float = float("-inf")
    ready: bool = False
    _locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = field(
        default_factory=weakref.WeakKeyDictionary
    )

    def fresh(self) -> bool:
        return time.monotonic() - self.at < READY_CACHE_S

    def lock(self) -> asyncio.Lock:
        # One per event loop: a lock belongs to the loop it first waited in.
        return self._locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


class ServerTiming:
    """Sends the request's wait for its database connection (``platform/db.py``
    session_dependency) as ``Server-Timing: db-wait;dur=<ms>`` (W3C Server Timing), on every
    response of a request that took one, errors included (ADR-029 §9)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})

        async def send_with_timing(message: Message) -> None:
            waited = state.get("db_wait_ms")
            if message["type"] == "http.response.start" and waited is not None:
                headers = list(message.get("headers", []))
                headers.append((b"server-timing", f"db-wait;dur={waited:.1f}".encode()))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_timing)


#: What every API response carries unless it sets the header itself (OWASP Secure Headers
#: Project; ASVS 4.0.3 14.4). The API serves JSON, so its policy allows no content and no
#: framing.
SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"strict-transport-security", b"max-age=63072000; includeSubDomains"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
)
#: ``Cache-Control`` when a response sets none: one with an ETag may be kept and revalidated
#: each time (platform/conditional.py sends the same); any other is not stored at all (OWASP
#: Secure Headers Project recommends ``no-store, max-age=0``).
REVALIDATE = b"private, no-cache"
NO_STORE = b"no-store, max-age=0"
UNHANDLED_TITLE = DATABASE_ERROR_TITLE
#: Where the API's own documentation is served: local, test and demo only (ASVS 14.3.2).
DOCS_ENVIRONMENTS = frozenset({"local", "test", "demo"})


def docs_urls(environment: str) -> dict[str, str | None]:
    """FastAPI's documentation routes for ``environment``: all off outside local, test, demo."""
    on = environment in DOCS_ENVIRONMENTS
    return {
        "openapi_url": "/openapi.json" if on else None,
        "docs_url": "/docs" if on else None,
        "redoc_url": "/redoc" if on else None,
    }


def with_security_headers(
    headers: list[tuple[bytes, bytes]], *, docs: bool = False
) -> list[tuple[bytes, bytes]]:
    """``headers`` plus each of ``SECURITY_HEADERS`` and a ``Cache-Control`` they lack."""
    present = {name.lower() for name, _ in headers}
    added = [
        (name, value)
        for name, value in SECURITY_HEADERS
        if name not in present and not (docs and name == b"content-security-policy")
    ]
    if b"cache-control" not in present:
        added.append((b"cache-control", REVALIDATE if b"etag" in present else NO_STORE))
    return [*headers, *added]


class SecurityHeaders:
    """Adds ``SECURITY_HEADERS`` and a ``Cache-Control`` to every HTTP response, errors and
    304s included, each only when the response does not set it: a route's own
    ``Cache-Control`` or ``Content-Security-Policy`` stands. The documentation pages
    (``html_paths``, local, test and demo only) load Swagger UI and ReDoc from a CDN, so they
    get no ``Content-Security-Policy``."""

    def __init__(self, app: ASGIApp, html_paths: frozenset[str] = frozenset()) -> None:
        self.app = app
        self.html_paths = html_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        docs = scope.get("path") in self.html_paths

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = with_security_headers(list(message.get("headers", [])), docs=docs)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


class ResponseAbortedError(Exception):
    """A response failed after it had begun; the server closes the connection."""


class UnhandledErrors:
    """The outermost middleware: an exception that no handler took becomes the generic 500
    problem (``code: internal_error``) with the security headers, never Starlette's plain
    text 500 and the server's traceback. The log line has the exception's types, a database
    cause's SQLSTATE, the code line and the route's template only: an exception's text, and a
    traceback's, can hold values. A response that had already begun cannot be replaced: it is
    cut off (``ResponseAbortedError``, with no cause attached)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_tracking(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, send_tracking)
        except Exception as exc:
            cause = exc.__cause__
            sqlstate = getattr(getattr(cause, "orig", None), "sqlstate", None)
            log.error(
                "unhandled error %s (%s%s) at %s on %s %s",
                type(exc).__name__,
                type(cause).__name__ if cause is not None else "no cause",
                f", SQLSTATE {sqlstate}"
                if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate)
                else "",
                _our_frame(exc),
                scope.get("method", "?"),
                getattr(scope.get("route"), "path", "unknown"),
            )
            if started:
                raise ResponseAbortedError("the response failed after it had begun") from None
            body = json.dumps(
                {
                    "type": "about:blank",
                    "title": UNHANDLED_TITLE,
                    "status": 500,
                    "instance": scope.get("path", ""),
                    "code": "internal_error",
                }
            ).encode()
            headers = [
                (b"content-type", PROBLEM_JSON.encode()),
                (b"content-length", str(len(body)).encode()),
            ]
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": with_security_headers(headers),
                }
            )
            await send({"type": "http.response.body", "body": body})


def _our_frame(exc: BaseException) -> str:
    """The innermost line of this package that the exception passed through, or "unknown"."""
    ours = [
        f
        for f in traceback.extract_tb(exc.__traceback__)
        if f"{os.sep}cloudoptics{os.sep}" in f.filename
    ]
    if not ours:
        return "unknown"
    frame = ours[-1]
    return f"{frame.filename.rsplit(f'{os.sep}cloudoptics{os.sep}', 1)[-1]}:{frame.lineno}"


def _problem(request: Request, status: int, title: str, **extra: object) -> JSONResponse:
    """RFC 9457 problem details (docs/09 §3.4)."""
    return JSONResponse(
        status_code=status,
        media_type=PROBLEM_JSON,
        content={
            "type": "about:blank",
            "title": title,
            "status": status,
            "instance": request.url.path,
            **extra,
        },
    )


def create_app() -> FastAPI:
    settings = get_settings()
    settings.require_aws_connection_settings()
    docs = docs_urls(settings.environment)
    app = FastAPI(
        title="Cloudoptics API",
        version=__version__,
        lifespan=lifespan,
        openapi_url=docs["openapi_url"],
        docs_url=docs["docs_url"],
        redoc_url=docs["redoc_url"],
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["authorization", "content-type", "if-none-match"],
        expose_headers=["etag", "retry-after", "ratelimit", "ratelimit-policy", "server-timing"],
    )
    app.add_middleware(ServerTiming)
    # Outside CORS, so preflights and every error response get the headers too.
    html = {docs["docs_url"], docs["redoc_url"], app.swagger_ui_oauth2_redirect_url}
    app.add_middleware(
        SecurityHeaders, html_paths=frozenset(p for p in html if p and docs["docs_url"])
    )
    # Outermost: whatever no handler took becomes the generic 500 (it adds the headers).
    app.add_middleware(UnhandledErrors)

    @app.exception_handler(NotModified)
    async def not_modified(request: Request, exc: NotModified) -> Response:
        return Response(status_code=304, headers=exc.headers)

    @app.exception_handler(costmap_deploy_routes.DeployNotAvailableError)
    async def deploy_not_available(request: Request, exc: Exception) -> JSONResponse:
        return costmap_deploy_routes.not_available()

    @app.exception_handler(StarletteHTTPException)
    async def http_problem(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        extra = {"code": exc.code} if isinstance(exc, ApiProblem) else {}
        response = _problem(request, exc.status_code, str(exc.detail), **extra)
        for key, value in (exc.headers or {}).items():
            response.headers[key] = value
        return response

    @app.exception_handler(PoolTimeoutError)
    @app.exception_handler(JobQueueBusyError)
    async def busy(request: Request, exc: Exception) -> JSONResponse:
        """A pool stayed full for its whole timeout: the request waited its turn and the
        database is still busy. 503 with when to try again, never a 500 or a stack trace."""
        route = getattr(request.scope.get("route"), "path", "unknown")
        log.warning("busy: %s on %s %s", type(exc).__name__, request.method, route)
        response = _problem(request, 503, BUSY_TITLE, code="busy")
        response.headers["Retry-After"] = str(BUSY_RETRY_AFTER_S)
        return response

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        """PostgreSQL out of connection slots (53300) is the same "busy" (ADR-029 §4); any
        other database error stays a 500. Its body is generic, and its log line has the
        exception's types, the SQLSTATE, the code line and the route's template only: the
        error's text, and a traceback's, can hold the statement, values (a unique violation's
        DETAIL) and constraint names."""
        if isinstance(exc, OperationalError) and too_many_connections(exc):
            return await busy(request, exc)
        route = getattr(request.scope.get("route"), "path", "unknown")
        cause = getattr(exc, "orig", None)
        log.error(
            "database error %s (%s, SQLSTATE %s) at %s on %s %s",
            type(exc).__name__,
            type(cause).__name__,
            getattr(cause, "sqlstate", None) or "none",
            _our_frame(exc),
            request.method,
            route,
        )
        return _problem(request, 500, DATABASE_ERROR_TITLE, code="internal_error")

    @app.exception_handler(RequestValidationError)
    async def validation_problem(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"field": ".".join(str(p) for p in e["loc"][1:]), "message": e["msg"]}
            for e in exc.errors()
        ]
        return _problem(request, 422, "Request validation failed", errors=errors)

    @app.get("/healthz", tags=["platform"])
    async def healthz() -> dict[str, str | None]:
        """Liveness: the process is up. ``build`` is the commit the image was built from (null
        for a local build): Deploy production promotes only the commit staging reports here."""
        build = settings.build_sha.strip().lower()
        return {
            "status": "ok",
            "version": __version__,
            "build": build if re.fullmatch(r"[0-9a-f]{40}", build) else None,
        }

    readiness = _Readiness()
    app.state.readiness = readiness

    async def database_ready() -> bool:
        try:
            async with asyncio.timeout(settings.readyz_timeout_s):
                async with get_probe_engine().connect() as conn:
                    await conn.execute(READY_SQL)
        except Exception:  # any failure means not ready; the response names no cause
            return False
        return True

    @app.get("/readyz", tags=["platform"])
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: PostgreSQL answers the app's runtime role, on /readyz's own connection
        and within ``readyz_timeout_s`` (ADR-029 §5). Busy requests never make it fail: App
        Platform stops sending traffic to an instance whose readiness check fails. One check
        runs at a time and its answer serves every call for ``READY_CACHE_S``."""
        if not readiness.fresh():
            async with readiness.lock():
                if not readiness.fresh():
                    readiness.ready = await database_ready()
                    readiness.at = time.monotonic()
        if not readiness.ready:
            return _problem(request, 503, "Database unavailable")
        return JSONResponse({"status": "ready", "environment": settings.environment})

    app.include_router(identity_routes.router)
    app.include_router(invite_routes.router)
    app.include_router(connector_access.intents_router)
    app.include_router(connector_access.callback_router)
    app.include_router(connector_handoff.router)
    app.include_router(connector_handoff.invite_router)
    # Before the shared connection routes: /connections/gcp is not a connection ID.
    app.include_router(gcp_routes.router)
    app.include_router(digitalocean_routes.router)
    app.include_router(azure_routes.router)
    app.include_router(azure_routes.consent_router)
    app.include_router(azure_signin_routes.router)
    app.include_router(connector_routes.router)
    app.include_router(connector_routes.accounts_router)
    app.include_router(costmap_routes.router)
    app.include_router(costmap_group_routes.router)
    app.include_router(costmap_cost_routes.router)
    app.include_router(costmap_diagram_routes.router)
    app.include_router(costmap_deploy_routes.router)
    app.include_router(costmap_arch_routes.router)
    app.include_router(costmap_review_routes.router)
    app.include_router(ingestion_routes.router)
    app.include_router(fx_routes.router)
    app.include_router(inventory_routes.router)
    app.include_router(recommendation_routes.router)
    app.include_router(recommendation_routes.settings_router)
    app.include_router(jira_routes.router)
    app.include_router(jira_routes.issue_router)
    app.include_router(audit_routes.router)
    app.include_router(budget_routes.router)
    app.include_router(credit_routes.router)
    app.include_router(trend_routes.router)
    app.include_router(commitment_routes.router)
    app.include_router(guardrail_routes.router)
    app.include_router(location_routes.router)
    app.include_router(billing_routes.router)
    app.include_router(billing_routes.webhook_router)
    app.include_router(anomaly_routes.router)
    app.include_router(anomaly_routes.settings_router)
    app.include_router(notification_routes.router)
    app.include_router(reporting_routes.router)
    app.include_router(reporting_routes.reports_router)
    app.include_router(review_routes.router)
    app.include_router(review_routes.link_router)
    app.include_router(privacy_routes.router)
    app.include_router(export_routes.router)
    app.include_router(support_routes.router)
    app.include_router(site_routes.router)
    app.include_router(analytics_routes.router)
    app.include_router(partner_routes.router)
    if settings.auth_mode == "dev":
        app.include_router(dev_routes.router)
    return app


app = create_app()
