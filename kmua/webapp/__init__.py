"""The FastAPI application factory.

One app serves three things on one port: the health endpoints, the JSON API, and
the built frontend. Keeping them together means a single listener to configure,
one TLS terminator in front, and no CORS in production.

Route order matters: the SPA is mounted at "/" and swallows everything, so it is
mounted last, after every API router.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import ORJSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kmua.config import app_config
from kmua.logger import logger
from kmua.webapp.errors import install_error_handlers
from kmua.webapp.metrics import runtime_metrics
from kmua.webapp.routers import system
from kmua.webapp.static import mount_static

__all__ = ["create_app"]

_METRICS_EXCLUDED_PATHS = frozenset({"/health", "/ready", "/api/admin/stats"})


class _ApiHeadersAndMetricsMiddleware:
    """Pure ASGI middleware for API security headers and latency metrics.

    Replaces two Starlette BaseHTTPMiddleware layers (which spawn extra anyio
    task groups and memory streams per request).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        track_metrics = path.startswith("/api/") and path not in _METRICS_EXCLUDED_PATHS
        started_at = time.monotonic() if track_metrics else 0.0
        status_code = 500

        async def send_with_headers(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 500)
                raw_headers: list[tuple[bytes, bytes]] = list(
                    message.get("headers", ())
                )
                present = {k.lower() for k, _ in raw_headers}
                if b"x-content-type-options" not in present:
                    raw_headers.append((b"x-content-type-options", b"nosniff"))
                if b"referrer-policy" not in present:
                    raw_headers.append((b"referrer-policy", b"same-origin"))
                message = {**message, "headers": raw_headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            if track_metrics:
                runtime_metrics.observe_api_request(
                    time.monotonic() - started_at, status_code
                )


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.debug("webapp: application started")
    yield
    logger.debug("webapp: application stopped")


def create_app(*, panel_enabled: bool | None = None) -> FastAPI:
    """Build the ASGI app.

    When the panel is disabled only the health endpoints are mounted, so
    container health checks keep working without exposing any management surface.
    """
    enabled = app_config.webapp if panel_enabled is None else panel_enabled

    app = FastAPI(
        title="kmua panel",
        version="1",
        lifespan=_lifespan,
        default_response_class=ORJSONResponse,
        # The panel is the only consumer and it is typed by hand; a public schema
        # endpoint would just be extra surface.
        docs_url="/api/docs" if app_config.debug else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if app_config.debug else None,
    )

    install_error_handlers(app)
    app.add_middleware(_ApiHeadersAndMetricsMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    app.include_router(system.router)

    if not enabled:
        logger.info("webapp: panel disabled, serving health endpoints only")
        return app

    if app_config.webapp_allow_origins:
        # Development only: the production build is served same-origin.
        logger.warning(
            "webapp: CORS enabled for "
            f"{app_config.webapp_allow_origins} - do not use this in production"
        )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(app_config.webapp_allow_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type"],
        )

    from kmua.webapp.routers import admin, agent_runs, auth, chats, me

    app.include_router(auth.router)
    app.include_router(me.router)
    app.include_router(chats.router)
    app.include_router(admin.router)
    app.include_router(agent_runs.router)

    # Mounted last: this catch-all must not shadow the API routes.
    mount_static(app)

    return app
