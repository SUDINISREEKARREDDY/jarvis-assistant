"""Uniform error responses.

Every error body has the same shape:
``{"detail": str, "code": str, "request_id": str}`` plus an optional ``errors``
list for validation problems. Messages are fixed, user-safe strings: raw
exception text, SQL, paths and Ollama error bodies are never returned.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi.responses import JSONResponse
from starlette.types import Scope


class APIError(Exception):
    def __init__(self, status_code: int, code: str, message: str,
                 headers: Optional[Dict[str, str]] = None,
                 errors: Optional[list] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers
        self.errors = errors


def _request_id_from_scope(scope: Scope) -> str:
    return scope.get("state", {}).get("request_id", "-")


def error_response(scope: Scope, status_code: int, code: str, message: str,
                   headers: Optional[Dict[str, str]] = None,
                   extra: Optional[Dict[str, Any]] = None) -> JSONResponse:
    """Uniform error body. ``detail`` keeps FastAPI's conventional key."""
    body: Dict[str, Any] = {
        "detail": message,
        "code": code,
        "request_id": _request_id_from_scope(scope),
    }
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status_code, headers=headers)


HTTP_CODES = {400: "bad_request", 404: "not_found", 405: "method_not_allowed",
              413: "payload_too_large", 415: "unsupported_media_type"}
