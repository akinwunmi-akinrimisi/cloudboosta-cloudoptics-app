"""API process entry point."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from cloudoptics import __version__
from cloudoptics.analytics import routes as analytics_routes
from cloudoptics.analytics import site as site_routes
from cloudoptics.anomalies import routes as anomaly_routes
from cloudoptics.audit import routes as audit_routes
from cloudoptics.budgets import routes as budget_routes
from cloudoptics.commitments import routes as commitment_routes
from cloudoptics.connectors import access as connector_access
from cloudoptics.connectors import handoff as connector_handoff
from cloudoptics.connectors import routes as connector_routes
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
from cloudoptics.inventory import routes as inventory_routes
from cloudoptics.notifications import routes as notification_routes
from cloudoptics.platform.api import ApiProblem
from cloudoptics.platform.conditional import NotModified
from cloudoptics.platform.db import get_probe_engine
from cloudoptics.platform.jobs import JobQueueBusyError, get_job_app
from cloudoptics.platform.settings import get_settings
from cloudoptics.privacy import routes as privacy_routes
from cloudoptics.providers.azure import routes as azure_routes
from cloudoptics.providers.azure import signin_routes as azure_signin_routes
from cloudoptics.providers.digitalocean import routes as digitalocean_routes
from cloudoptics.providers.gcp import routes as gcp_routes
from cloudoptics.recommendations import routes as recommendation_routes
from cloudoptics.reporting import routes as reporting_routes
from cloudoptics.support import routes as support_routes
from cloudoptics.trends import routes as trend_routes

PROBLEM_JSON = "application/problem+json"
#: What a request gets when a connection pool stayed full for its whole timeout (ADR-029 §4).
BUSY_TITLE = "The service is busy. Try again in a few seconds."
BUSY_RETRY_AFTER_S = 5
READY_SQL = text("SELECT 1")

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the job queue once for the process and close it at shutdown (ADR-029 §7): every
    job a request queues reuses its small pool instead of opening one of its own. Inline jobs
    (local, tests, demo) need no queue."""
    if get_settings().jobs_mode != "queue":
        yield
        return
    async with get_job_app().open_async():
        yield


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
    app = FastAPI(
        title="Cloudoptics API",
        version=__version__,
        docs_url="/docs" if settings.environment != "production" else None,
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["authorization", "content-type", "if-none-match"],
        expose_headers=["etag", "retry-after", "ratelimit", "ratelimit-policy"],
    )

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

    @app.exception_handler(RequestValidationError)
    async def validation_problem(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"field": ".".join(str(p) for p in e["loc"][1:]), "message": e["msg"]}
            for e in exc.errors()
        ]
        return _problem(request, 422, "Request validation failed", errors=errors)

    @app.get("/healthz", tags=["platform"])
    async def healthz() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", tags=["platform"])
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: PostgreSQL answers the app's runtime role, on /readyz's own connection
        and within ``readyz_timeout_s`` (ADR-029 §5). Busy requests never make it fail: App
        Platform stops sending traffic to an instance whose readiness check fails."""
        try:
            async with asyncio.timeout(settings.readyz_timeout_s):
                async with get_probe_engine().connect() as conn:
                    await conn.execute(READY_SQL)
        except Exception:  # any failure means not ready; the response names no cause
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
    app.include_router(costmap_review_routes.router)
    app.include_router(ingestion_routes.router)
    app.include_router(fx_routes.router)
    app.include_router(inventory_routes.router)
    app.include_router(recommendation_routes.router)
    app.include_router(recommendation_routes.settings_router)
    app.include_router(audit_routes.router)
    app.include_router(budget_routes.router)
    app.include_router(credit_routes.router)
    app.include_router(trend_routes.router)
    app.include_router(commitment_routes.router)
    app.include_router(guardrail_routes.router)
    app.include_router(anomaly_routes.router)
    app.include_router(anomaly_routes.settings_router)
    app.include_router(notification_routes.router)
    app.include_router(reporting_routes.router)
    app.include_router(reporting_routes.reports_router)
    app.include_router(privacy_routes.router)
    app.include_router(export_routes.router)
    app.include_router(support_routes.router)
    app.include_router(site_routes.router)
    app.include_router(analytics_routes.router)
    if settings.auth_mode == "dev":
        app.include_router(dev_routes.router)
    return app


app = create_app()
