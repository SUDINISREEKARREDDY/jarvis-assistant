"""JARVIS FastAPI application.

Public contract preserved from the MVP:
* ``GET /``      -> {"assistant": "JARVIS", "status": "online"}
* ``POST /chat`` -> body {"message": str}; returns {"assistant": "JARVIS", "response": str, ...}

P0 hardening added around it:
* Host-header allowlist (DNS-rebinding protection), request-body size cap,
  input validation, concurrency cap, generic error messages with request IDs,
  server-side logging without prompt content, ``GET /health``, model fallback,
  and API docs disabled unless JARVIS_ENABLE_DOCS=true.

Run with ``./run.sh`` (preferred) or ``uvicorn backend.main:app --host 127.0.0.1 --port 8001``.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from backend.config import ALLOWED_HOST_HEADERS, Settings, load_settings
from backend.context import plan_first
from backend.errors import HTTP_CODES as _HTTP_CODES
from backend.errors import APIError, error_response
from backend.middleware import BodySizeLimitMiddleware, RequestIDMiddleware, request_id_var
from backend.ollama_service import OllamaError, OllamaService
from backend.validation import clean_text

__all__ = ["APIError", "ChatRequest", "ChatResponse", "app", "configure_logging",
           "create_app", "error_response"]

logger = logging.getLogger("jarvis")


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
class _RequestIDFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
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


# --------------------------------------------------------------------------- #
# Errors (APIError and error_response live in backend.errors; re-exported here)
# --------------------------------------------------------------------------- #
def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(APIError)
    async def _api_error(request: Request, exc: APIError) -> JSONResponse:
        extra = {"errors": exc.errors} if exc.errors else None
        return error_response(request.scope, exc.status_code, exc.code, exc.message, exc.headers,
                              extra=extra)

    @app.exception_handler(OllamaError)
    async def _ollama_error(request: Request, exc: OllamaError) -> JSONResponse:
        return error_response(request.scope, exc.status_code, exc.code, exc.public_message)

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
        return error_response(request.scope, 500, "internal_error", "Internal server error.")


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str

    @field_validator("message")
    @classmethod
    def _check_message(cls, value: str) -> str:
        return clean_text(value, field="message")


class ChatResponse(BaseModel):
    assistant: str = "JARVIS"
    response: str
    model: str


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #
def create_app(settings: Optional[Settings] = None,
               transport: Optional[httpx.AsyncBaseTransport] = None) -> FastAPI:
    """Build the app. ``transport`` lets tests replace Ollama with a fake."""
    settings = settings or load_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = OllamaService(settings, transport=transport)
        app.state.ollama = service
        app.state.chat_slots = asyncio.Semaphore(settings.max_concurrent_chats)
        logger.info("JARVIS starting: primary=%s fallback=%s docs=%s",
                    settings.primary_model, settings.fallback_model or "none", settings.enable_docs)
        try:
            yield
        finally:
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
    _install_error_handlers(app)

    # Starlette runs the last-added middleware first:
    # RequestID -> TrustedHost -> BodySizeLimit -> routes.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_body_bytes,
                       error_response=error_response)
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

    @app.post("/chat", response_model=ChatResponse)
    async def chat(body: ChatRequest, request: Request) -> ChatResponse:
        if len(body.message) > settings.max_message_chars:
            raise APIError(422, "message_too_long",
                           f"Message is too long (maximum {settings.max_message_chars} characters).")
        slots: asyncio.Semaphore = request.app.state.chat_slots
        if slots.locked():
            raise APIError(429, "busy", "JARVIS is busy with other requests. Try again shortly.",
                           headers={"Retry-After": "5"})
        plan = plan_first((), (), body.message)       # no memories, no history: P0 payload
        async with slots:
            result = await request.app.state.ollama.chat(plan)
        # Lengths only: prompt and answer text are never logged.
        logger.info("chat ok model=%s fallback=%s chars_in=%d chars_out=%d",
                    result.model, result.fallback_used, len(body.message), len(result.text))
        return ChatResponse(response=result.text, model=result.model)

    return app


# Module-level app so ``uvicorn backend.main:app`` keeps working.
app = create_app()
