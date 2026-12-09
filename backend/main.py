"""JARVIS FastAPI application.

Public contract preserved from the MVP:
* ``GET /``      -> {"assistant": "JARVIS", "status": "online"}
* ``POST /chat`` -> body {"message": str}; returns {"assistant": "JARVIS", "response": str, ...}

P0 hardening added around it:
* Host-header allowlist (DNS-rebinding protection), request-body size cap,
  input validation, concurrency cap, generic error messages with request IDs,
  server-side logging without prompt content, ``GET /health``, model fallback,
  and API docs disabled unless JARVIS_ENABLE_DOCS=true.

P1 (opt-in storage):
* The lifespan starts the database (a file when ``Settings.db_path`` is set,
  otherwise in memory: constraint C7), the session manager, the locks and the
  turn runner. Shutdown drains running turns, discards every unsaved session,
  closes the database and reports a failed close (``app.state.shutdown_failed``).
* Middleware order: RequestID → TrustedHost → OriginGuard → BodySizeLimit → routes.
* 32-hex IDs (session, conversation, memory) are masked in the access log.
* ``/app`` serves ``frontend/dist`` (GET only, strict CSP) when it has been built.

Run with ``./run.sh`` (preferred) or ``uvicorn backend.main:app --host 127.0.0.1 --port 8001``.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.api import conversations_router, memories_router
from backend.chat_service import ChatRequest, ChatResponse
from backend.chat_service import router as chat_router
from backend.concurrency import KeyedGate, TurnRunner
from backend.config import ALLOWED_HOST_HEADERS, Settings, load_settings
from backend.errors import HTTP_CODES as _HTTP_CODES
from backend.frontend_app import router as frontend_router
from backend.errors import APIError, api_error, error_response
from backend.middleware import BodySizeLimitMiddleware, RequestIDMiddleware, request_id_var
from backend.ollama_service import OllamaError, OllamaService
from backend.origin_guard import OriginGuard
from backend.sessions import SessionManager
from backend.storage.database import Database, FatalShutdownError, StorageUnavailable
from backend.storage.repositories import Duplicate, LimitReached, NotFound

__all__ = ["APIError", "ChatRequest", "ChatResponse", "app", "configure_logging",
           "create_app", "error_response"]

logger = logging.getLogger("jarvis")


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
class _RequestIDFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


_HEX_ID_RE = re.compile(r"[0-9a-f]{32}")


class _MaskIDsFilter(logging.Filter):
    """Replace 32-hex IDs in access-log paths (``/sessions/<id>/end``) with ``:id``.
    Session IDs are bearer-like secrets and are never logged."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(isinstance(a, str) for a in record.args):
            record.args = tuple(_HEX_ID_RE.sub(":id", a) if isinstance(a, str) else a
                                for a in record.args)
        return True


def configure_logging(level: str) -> None:
    """Attach one stderr handler to the ``jarvis`` logger (idempotent)."""
    root = logging.getLogger("jarvis")
    root.setLevel(level)
    if not any(getattr(h, "_jarvis", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler._jarvis = True  # type: ignore[attr-defined]
        handler.addFilter(_RequestIDFilter())
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"))
        root.addHandler(handler)
    root.propagate = False
    access = logging.getLogger("jarvis.access")
    if not any(isinstance(f, _MaskIDsFilter) for f in access.filters):
        access.addFilter(_MaskIDsFilter())


# --------------------------------------------------------------------------- #
# Errors (APIError and error_response live in backend.errors; re-exported here)
# --------------------------------------------------------------------------- #
def _install_error_handlers(app: FastAPI) -> None:
    def _from(request: Request, exc: APIError) -> JSONResponse:
        extra = {"errors": exc.errors} if exc.errors else None
        return error_response(request.scope, exc.status_code, exc.code, exc.message, exc.headers,
                              extra=extra)

    @app.exception_handler(APIError)
    async def _api_error(request: Request, exc: APIError) -> JSONResponse:
        return _from(request, exc)

    @app.exception_handler(OllamaError)
    async def _ollama_error(request: Request, exc: OllamaError) -> JSONResponse:
        return error_response(request.scope, exc.status_code, exc.code, exc.public_message)

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
        return _from(request, api_error(f"{exc.kind}_not_found"))

    @app.exception_handler(Duplicate)
    async def _duplicate(request: Request, exc: Duplicate) -> JSONResponse:
        return _from(request, api_error("memory_duplicate"))

    @app.exception_handler(LimitReached)
    async def _limit(request: Request, exc: LimitReached) -> JSONResponse:
        return _from(request, api_error("memory_limit_reached"))

    @app.exception_handler(StorageUnavailable)
    async def _storage_closing(request: Request, exc: StorageUnavailable) -> JSONResponse:
        logger.warning("storage unavailable type=%s", type(exc).__name__)
        return _from(request, api_error("storage_unavailable"))

    @app.exception_handler(sqlite3.DatabaseError)
    async def _storage_error(request: Request, exc: sqlite3.DatabaseError) -> JSONResponse:
        # Type only: the SQLite message is never returned or logged (design §6.4).
        if isinstance(exc, sqlite3.IntegrityError):          # only possible through a bug
            logger.error("storage integrity error type=%s", type(exc).__name__)
            return _from(request, api_error("internal_error"))
        logger.error("storage error type=%s", type(exc).__name__)
        return _from(request, api_error("storage_unavailable"))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo the submitted input back (FastAPI's default does).
        errors: List[Dict[str, Any]] = [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
            for e in exc.errors()
        ]
        return error_response(request.scope, 422, "invalid_request", "Invalid request.",
                              extra={"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, f"http_{exc.status_code}")
        message = exc.detail if isinstance(exc.detail, str) and exc.status_code < 500 else "Request failed."
        return error_response(request.scope, exc.status_code, code, message,
                              headers=getattr(exc, "headers", None))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # Type only: exception messages can contain user data or internal paths.
        logger.error("unhandled error type=%s", type(exc).__name__)
        # This handler runs in Starlette's ServerErrorMiddleware, outside RequestIDMiddleware,
        # so the X-Request-ID header must be added here (design §7.1: every response has it).
        rid = request.scope.get("state", {}).get("request_id")
        return error_response(request.scope, 500, "internal_error", "Internal server error.",
                              headers={"X-Request-ID": rid} if rid else None)


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #
SWEEP_INTERVAL_SECONDS = 30.0


async def _sweep_forever(app: FastAPI) -> None:
    """Discard idle sessions (and release their conversation locks) without waiting for a request."""
    interval = min(SWEEP_INTERVAL_SECONDS, app.state.settings.session_idle_seconds / 4)
    while True:
        await asyncio.sleep(interval)
        try:
            app.state.sessions.sweep()
        except Exception as e:                                 # never let the sweeper die silently
            logger.error("session sweep failed type=%s", type(e).__name__)


def create_app(settings: Optional[Settings] = None,
               transport: Optional[httpx.AsyncBaseTransport] = None,
               *, clock: Optional[Callable[[], int]] = None) -> FastAPI:
    """Build the app. ``transport`` lets tests replace Ollama with a fake; ``clock`` (unix ms)
    can be replaced too (also later, through ``app.state.clock``)."""
    settings = settings or load_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.shutdown_failed = False
        db = Database(settings)
        await db.start()                       # a failed start raises: JARVIS does not serve
        app.state.db = db
        service = OllamaService(settings, transport=transport)
        app.state.ollama = service
        app.state.chat_slots = asyncio.Semaphore(settings.max_concurrent_chats)
        app.state.gate = KeyedGate()           # per conversation
        app.state.session_locks = KeyedGate()  # per session: a reply or a save is running
        app.state.runner = TurnRunner()
        app.state.sessions = SessionManager(
            idle_seconds=settings.session_idle_seconds, max_sessions=settings.max_sessions,
            clock=lambda: app.state.clock(), conversation_gate=app.state.gate,
            session_locks=app.state.session_locks)
        sweeper = asyncio.create_task(_sweep_forever(app), name="jarvis-session-sweeper")
        logger.info("JARVIS starting: primary=%s fallback=%s docs=%s persistence=%s",
                    settings.primary_model, settings.fallback_model or "none", settings.enable_docs,
                    "off" if db.in_memory else "on")
        try:
            yield
        finally:
            sweeper.cancel()
            await asyncio.gather(sweeper, return_exceptions=True)
            await app.state.runner.drain(timeout=3 * settings.request_timeout + 30)
            discarded = app.state.sessions.discard_all(reason="shutdown")
            if discarded:
                logger.info("discarded %d unsaved session(s) at shutdown", discarded)
            try:
                await db.close()
            except FatalShutdownError:
                app.state.shutdown_failed = True
                logger.critical("database shutdown failed; exiting with status 1")
            await service.aclose()

    docs = settings.enable_docs
    app = FastAPI(
        title="JARVIS Local AI Assistant",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    app.state.clock = clock or _now_ms
    app.state.shutdown_failed = False
    _install_error_handlers(app)

    # Starlette runs the last-added middleware first:
    # RequestID -> TrustedHost -> OriginGuard -> BodySizeLimit -> routes.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes,
                       error_response=error_response)
    app.add_middleware(OriginGuard, port=settings.port, error_response=error_response)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(ALLOWED_HOST_HEADERS))
    app.add_middleware(RequestIDMiddleware)

    @app.get("/")
    async def root() -> Dict[str, str]:
        return {"assistant": "JARVIS", "status": "online"}

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        report = await request.app.state.ollama.health()
        status_code = 503 if report["status"] == "unavailable" else 200
        return JSONResponse(report, status_code=status_code)

    app.include_router(chat_router)
    app.include_router(conversations_router)
    app.include_router(memories_router)
    app.include_router(frontend_router)      # /app: the built web interface, if present
    app.include_router(__import__("backend.api.voice", fromlist=["router"]).router)  # Run 4 (E2): /voice/*
    return app


# Module-level app so ``uvicorn backend.main:app`` keeps working.
app = create_app()
