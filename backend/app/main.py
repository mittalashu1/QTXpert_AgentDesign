"""FastAPI application entrypoint."""
import asyncio
import logging
import os

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.middleware import AuditTrailMiddleware, RateLimitMiddleware, SecurityHeadersMiddleware
from app.api.routes import (
    auth,
    autopilot,
    document_intelligence,
    executions,
    execution_plans,
    export,
    health,
    local_runners,
    requirements,
    retention,
    settings,
    test_cases,
    uploads,
    usage,
)
from app.config import get_settings
from app.database.session import AsyncSessionLocal
from app.services.data_retention import cleanup_generated_data
from app.services.autopilot_recovery import recover_interrupted_autopilot_jobs
from app.services.autopilot_resume import resume_lost_web_runs
from app.services.autopilot import AutopilotPrototypeService
from app.services.cost_catalog import refresh_cost_catalog_if_due

settings_obj = get_settings()

logging.basicConfig(level=settings_obj.LOG_LEVEL)
# httpx INFO records include complete request URLs; presigned AWS upload URLs are bearer credentials.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# Androguard is very verbose at DEBUG and can flood production logs while parsing
# large APK resource tables. Keep application logs useful without affecting analysis.
logging.getLogger("androguard").setLevel(logging.WARNING)
logger = logging.getLogger("qtxpert")


def create_app() -> FastAPI:
    show_reference = settings_obj.APP_ENV != "production"
    app = FastAPI(
        title=settings_obj.APP_NAME,
        version="0.4.0-document-intelligence",
        # The interactive reference lists every route, so it stays off in production.
        docs_url="/api/docs" if show_reference else None,
        redoc_url="/api/redoc" if show_reference else None,
        openapi_url="/api/openapi.json" if show_reference else None,
    )

    # The last one added runs first. CORS wraps the limiter, so that a browser
    # can read a "Rate limit exceeded" answer instead of seeing a network error.
    app.add_middleware(AuditTrailMiddleware, settings=settings_obj)
    app.add_middleware(RateLimitMiddleware, settings=settings_obj)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings_obj.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(SecurityHeadersMiddleware, settings=settings_obj)
    if os.environ.get("AWS_APM_ENABLED") == "true":
        # Installed with the AWS telemetry package and only needed when it is on.
        from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware

        app.add_middleware(
            OpenTelemetryMiddleware,
            default_span_details=lambda scope: (scope.get("method", scope["type"]), {}),
        )

    prefix = settings_obj.API_V1_PREFIX
    app.include_router(auth.router, prefix=prefix)
    app.include_router(requirements.router, prefix=prefix)
    app.include_router(retention.router, prefix=prefix)
    app.include_router(uploads.router, prefix=prefix)
    app.include_router(document_intelligence.router, prefix=prefix)
    app.include_router(test_cases.router, prefix=prefix)
    app.include_router(executions.router, prefix=prefix)
    app.include_router(local_runners.router, prefix=prefix)
    app.include_router(execution_plans.router, prefix=prefix)
    app.include_router(autopilot.router, prefix=prefix)
    app.include_router(export.router, prefix=prefix)
    app.include_router(settings.router, prefix=prefix)
    app.include_router(usage.router, prefix=prefix)
    app.include_router(health.router, prefix=prefix)

    @app.on_event("shutdown")
    async def close_shared_storage_connections() -> None:
        from app.services.object_storage import close_object_storage

        await close_object_storage()

    @app.on_event("startup")
    async def continue_lost_web_runs() -> None:
        app.state.autopilot_resume = (
            asyncio.create_task(resume_lost_web_runs(settings_obj)) if settings_obj.AUTOPILOT_RESUME_WEB_RUNS else None
        )

    @app.on_event("startup")
    async def recover_autopilot_after_restart() -> None:
        logger.info(
            "Database connection pool configured size=%s max_overflow=%s",
            settings_obj.DB_POOL_SIZE,
            settings_obj.DB_MAX_OVERFLOW,
        )
        # Recovery is opt-in. A large APK replay belongs on a worker/queue; doing
        # it automatically on the web instance can starve authentication during
        # Render deploys and trigger the 512 MiB memory limit.
        if not settings_obj.AUTOPILOT_RECOVERY_ENABLED:
            logger.info("Autopilot restart recovery disabled; skipping startup scan")
            app.state.autopilot_recovery = None
            return
        app.state.autopilot_recovery = asyncio.create_task(
            recover_interrupted_autopilot_jobs(settings_obj)
        )

    @app.on_event("startup")
    async def schedule_generated_data_retention() -> None:
        # Retention is intentionally opt-in and detached from HTTP startup.
        # The normal production path is the admin-confirmed endpoint or the
        # one-shot script; this hook is available only for an explicitly
        # configured single-instance deployment/cron replacement.
        if not (
            settings_obj.DATA_RETENTION_ENABLED
            and settings_obj.DATA_RETENTION_RUN_ON_STARTUP
        ):
            logger.info("Generated-data startup retention disabled; skipping cleanup")
            app.state.data_retention = None
            return

        async def _run_retention() -> None:
            try:
                async with AsyncSessionLocal() as session:
                    await cleanup_generated_data(session, settings_obj, dry_run=False)
            except Exception:
                logger.exception("Generated-data startup retention failed")

        app.state.data_retention = asyncio.create_task(_run_retention())

    @app.on_event("startup")
    async def cleanup_autopilot_staging() -> None:
        """Sweep abandoned atomic-write files without querying the database."""
        try:
            app.state.autopilot_staging_cleanup = asyncio.create_task(
                AutopilotPrototypeService(settings_obj).cleanup_local_staging()
            )
        except Exception:
            # A storage permission issue must never prevent the API from
            # starting; the next materialization attempt will retry the sweep.
            logger.exception("Autopilot staging cleanup could not be scheduled")
            app.state.autopilot_staging_cleanup = None

    @app.on_event("startup")
    async def schedule_cost_catalog_refresh() -> None:
        """Refresh provider plan/usage metadata without delaying HTTP startup.

        The task is intentionally detached from the request path.  The Cost
        Center endpoint also refreshes a stale snapshot on demand, so a cold
        start or a transient database/provider outage remains visible as a
        partial catalog rather than breaking the application.
        """
        if not settings_obj.COST_CENTER_AUTO_REFRESH_ENABLED:
            logger.info("Cost Center automatic refresh disabled")
            app.state.cost_catalog_refresh = None
            return

        async def _run_catalog_refresh() -> None:
            try:
                async with AsyncSessionLocal() as session:
                    await refresh_cost_catalog_if_due(session, settings_obj)
                logger.info("Cost Center catalog refresh check completed")
            except Exception:
                logger.exception("Cost Center catalog refresh failed")

        app.state.cost_catalog_refresh = asyncio.create_task(_run_catalog_refresh())

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "An unexpected error occurred."},
        )

    @app.get("/")
    async def root():
        return {"service": settings_obj.APP_NAME, "status": "running"}

    @app.head("/")
    async def root_head():
        # Render may probe a web service with HEAD / when no explicit health
        # path is configured. FastAPI does not automatically register HEAD for
        # a GET route, so make that probe a clean 200 response.
        return None

    return app


app = create_app()


