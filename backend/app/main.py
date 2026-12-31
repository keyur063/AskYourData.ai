"""
AskYourData.ai — FastAPI application entrypoint.

Mounts all API routers, enforces environment-aware CORS and endpoint exposure,
attaches per-request correlation IDs, and guarantees sanitized JSON responses
for unexpected unhandled exceptions.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import uuid
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import catalog, files, me, query, workspaces
from app.core.body_limit import RequestBodyLimitMiddleware
from app.core.config import Settings, settings
from app.core.logging import get_logger, request_id_ctx
from app.core.security import CurrentUser, require_user

logger = get_logger(__name__)

_ALLOWED_CORS_METHODS: list[str] = ["GET", "POST", "DELETE", "OPTIONS"]
_ALLOWED_CORS_HEADERS: list[str] = [
    "Authorization",
    "Content-Type",
    "Accept",
    "X-Request-ID",
]
_EXPOSED_CORS_HEADERS: list[str] = [
    "X-Request-ID",
    "X-Result-Truncated",
    "X-Relationship-Detection",
    "Retry-After",
]


def create_app(app_settings: Settings | None = None) -> FastAPI:
    """Construct the FastAPI application for the configured runtime environment."""
    active_settings = app_settings or settings
    active_settings.validate_for_runtime()
    is_prod = active_settings.is_production
    cors_origins = active_settings.parsed_cors_origins()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        active_settings.validate_for_runtime()
        logger.info(
            "Starting AskYourData.ai env=%s cors_origins=%d",
            active_settings.app_env,
            len(cors_origins),
        )
        yield

    application = FastAPI(
        title="AskYourData.ai",
        version="0.1.0-lean",
        description="Natural-language queries over your CSV and Excel data.",
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
        lifespan=_lifespan,
    )

    # -----------------------------------------------------------------------
    # Pre-parsing bounded request-body limit (P0-5) — registered before CORS
    # and request-id so Starlette wraps it inside them (CORS/request-id still
    # run on 413 responses, while body limiting runs BEFORE multipart parsing).
    # -----------------------------------------------------------------------
    application.add_middleware(RequestBodyLimitMiddleware)

    # -----------------------------------------------------------------------
    # CORS — explicit origins only (no wildcards, no ambient credentials;
    # authentication uses explicit Authorization: Bearer <jwt> headers).
    # -----------------------------------------------------------------------
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=_ALLOWED_CORS_METHODS,
        allow_headers=_ALLOWED_CORS_HEADERS,
        expose_headers=_EXPOSED_CORS_HEADERS,
    )

    # -----------------------------------------------------------------------
    # Request-ID middleware — attaches a UUID to every request so every log
    # line for that request is traceable.
    # -----------------------------------------------------------------------
    @application.middleware("http")
    async def attach_request_id(request: Request, call_next):
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        token = request_id_ctx.set(request_id)
        try:
            response = await call_next(request)
        finally:
            request_id_ctx.reset(token)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "method=%s path=%s status=%s",
            request.method,
            request.url.path,
            response.status_code,
        )
        return response

    # -----------------------------------------------------------------------
    # Sanitized fallback handler for unexpected unhandled server errors.
    # Never exposes stack traces, credentials, SQL internals, or raw payloads.
    # -----------------------------------------------------------------------
    @application.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception):
        req_id = getattr(request.state, "request_id", None) or request_id_ctx.get("-")
        logger.error(
            "Unhandled server error method=%s path=%s err_type=%s",
            request.method,
            request.url.path,
            type(exc).__name__,
        )
        headers = {"X-Request-ID": req_id} if req_id and req_id != "-" else {}
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error.", "request_id": req_id},
            headers=headers,
        )

    # -----------------------------------------------------------------------
    # Routers
    # -----------------------------------------------------------------------
    application.include_router(
        workspaces.router, prefix="/workspaces", tags=["workspaces"]
    )
    application.include_router(files.router, tags=["files"])
    application.include_router(catalog.router, tags=["catalog"])
    application.include_router(query.router, tags=["query"])
    application.include_router(me.router, tags=["me"])

    # -----------------------------------------------------------------------
    # Meta routes
    # -----------------------------------------------------------------------
    @application.get("/health", tags=["meta"])
    async def health(request: Request):
        """Liveness check — returns 200 when the server is up."""
        return JSONResponse(
            {
                "status": "ok",
                "version": "0.1.0-lean",
                "request_id": getattr(request.state, "request_id", "-"),
            }
        )

    if not is_prod:
        @application.get("/auth-test", tags=["meta"])
        async def auth_test(
            current_user: Annotated[CurrentUser, Depends(require_user)],
        ):
            """Development-only JWT verification route (disabled in production)."""
            return {"authenticated": True, "user_id": current_user.user_id}

    return application


app = create_app()
