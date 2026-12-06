import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as SATimeoutError
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .hub import hub
from .metrics import metrics
from .routes import admin, auth, chats, keys, me, messages, misc, plus, shop, sync, uploads, users, web
from . import home
from .util import ApiError
from . import ws, tasks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("connect")
CLIENT_RE = re.compile(r"^(android|windows|linux|macos|web|test)/[\w.\-]+ \(build (\d+)\)$")


class CommonHeaders:
    """Client version gate, security headers and request metrics. A plain ASGI middleware: the decorator-style
    BaseHTTPMiddleware costs a task and memory streams per request (~8 % of the CPU in the load test)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        path = scope.get("path", "")
        req_headers = Headers(scope=scope)
        client = req_headers.get("x-connect-client")
        if client and path.startswith("/api/") and path != "/api/v1/meta":
            m = CLIENT_RE.match(client)
            if m and int(m.group(2)) < settings.min_client_build:
                resp = JSONResponse({"error": {"code": "client_outdated", "message": "Обновите приложение Connect"}}, status_code=426)
                await resp(scope, receive, send)
                metrics.observe("client_outdated", 426, time.perf_counter() - start)
                return
        https = scope.get("scheme") == "https" or req_headers.get("x-forwarded-proto") == "https"
        status = 500

        async def send_with_headers(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                h = MutableHeaders(scope=message)
                h["X-Content-Type-Options"] = "nosniff"
                h["Referrer-Policy"] = "no-referrer"
                h["X-Frame-Options"] = "DENY"
                if "cache-control" not in h:
                    h["Cache-Control"] = "no-store"
                if https:
                    h["Strict-Transport-Security"] = "max-age=31536000"
            await send(message)
        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            route = scope.get("route")
            metrics.observe(getattr(route, "path", "unmatched"), status, time.perf_counter() - start)


def create_app(run_background: bool = True) -> FastAPI:
    settings.validate()

    @asynccontextmanager
    async def lifespan(app):
        hub.bind(asyncio.get_running_loop())
        # threads for sync endpoints (anyio default 40): under full load fewer threads fight less over the GIL —
        # in the load test 16 instead of 40 cut message latency by about a fifth at the same throughput
        anyio.to_thread.current_default_thread_limiter().total_tokens = settings.threadpool_size
        task = asyncio.create_task(tasks.loop()) if run_background else None
        log.info("Connect server started env=%s sms=%s blobs=%s", settings.environment, settings.sms_provider, settings.blob_backend)
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Connect API", version="1.0.0", lifespan=lifespan,
                  docs_url="/api/docs" if settings.environment != "production" else None, redoc_url=None)

    @app.exception_handler(ApiError)
    async def api_error(_, exc: ApiError):
        headers = {"Retry-After": str(exc.extra["retry_after"])} if "retry_after" in exc.extra else None
        return JSONResponse({"error": {"code": exc.code, "message": exc.message, **exc.extra}}, status_code=exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_, exc: RequestValidationError):
        fields = [".".join(str(p) for p in e.get("loc", [])[1:]) for e in exc.errors()][:5]
        return JSONResponse({"error": {"code": "validation", "message": "Некорректные данные запроса", "fields": fields}}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_, exc: StarletteHTTPException):
        return JSONResponse({"error": {"code": "http_" + str(exc.status_code), "message": str(exc.detail)}}, status_code=exc.status_code)

    @app.exception_handler(SATimeoutError)
    async def overloaded(_, exc: SATimeoutError):
        # no pooled database connection became free in DB_POOL_TIMEOUT seconds: tell clients to retry instead of a 500
        log.warning("database pool exhausted")
        return JSONResponse({"error": {"code": "overloaded", "message": "Сервер перегружен, повторите через несколько секунд"}},
                            status_code=503, headers={"Retry-After": "5"})

    @app.exception_handler(Exception)
    async def unhandled(_, exc: Exception):
        log.error("unhandled error: %s", type(exc).__name__)  # never log bodies, tokens or codes
        return JSONResponse({"error": {"code": "internal", "message": "Внутренняя ошибка сервера"}}, status_code=500)

    app.add_middleware(CommonHeaders)

    for r in (auth.router, me.router, users.router, keys.router, chats.router, messages.router, sync.router,
              uploads.router, misc.router, plus.router, plus.pages, ws.router, web.router, admin.router, shop.router,
              home.router):
        app.include_router(r)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        from sqlalchemy import text
        from . import db as dbmod
        with dbmod.engine.connect() as c:
            c.execute(text("SELECT 1"))
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def root():
        return {"service": "Connect API", "api": "/api/v1/meta"}

    return app


app = create_app()
