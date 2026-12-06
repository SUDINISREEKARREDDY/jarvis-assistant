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


# P1 error catalogue (design §7.2 and docs/P1_SESSION_API.md §4): code -> (status, exact detail).
# Codes produced elsewhere with their own text (P0 Ollama codes, message_too_long, busy,
# invalid_request) keep their existing sources.
RETRY_AFTER = {"Retry-After": "5"}
CATALOGUE: Dict[str, tuple] = {
    "forbidden_origin": (403, "Cross-site requests are not allowed."),
    "invalid_cursor": (422, "Invalid pagination cursor."),
    "secret_detected": (422, "This looks like a secret, so it can't be saved. Secret detection is "
                             "heuristic and may not catch every secret."),
    "context_overflow": (422, "This message plus your saved memories is too long for the model's "
                              "context. Shorten the message or remove some memories."),
    "conversation_not_found": (404, "Conversation not found."),
    "memory_not_found": (404, "Memory not found."),
    "session_not_found": (404, "Session not found or expired."),
    "conversation_busy": (409, "This conversation is busy. Try again when the current reply finishes."),
    "conversation_incomplete": (409, "This conversation has an unanswered message from an earlier "
                                     "failure and can't be continued. Delete it, or run: "
                                     "python -m backend --repair-incomplete"),
    "conversation_changed": (409, "This conversation changed since the session started. "
                                  "Nothing was saved."),
    "memory_duplicate": (409, "An identical memory already exists."),
    "memory_limit_reached": (409, "Memory is full (50 memories or 768 estimated tokens). Delete or "
                                  "shorten a memory first."),
    "session_ended": (409, "This session has ended. Start a new session."),
    "session_not_ended": (409, "End the session before answering the save question."),
    "session_busy": (409, "A reply is still being generated in this session."),
    "session_full": (409, "This session is full. End it and start a new one."),
    "busy": (429, "JARVIS is busy with other requests. Try again shortly."),
    "too_many_sessions": (429, "Too many open sessions. End one first."),
    "internal_error": (500, "Internal server error."),
    "storage_unavailable": (503, "Local storage is unavailable. Nothing was saved."),
}
_WITH_RETRY_AFTER = {"conversation_busy", "session_busy", "busy"}


def api_error(code: str, errors: Optional[list] = None) -> APIError:
    """Build the APIError for a catalogued code (exact status, text and headers)."""
    status, detail = CATALOGUE[code]
    headers = dict(RETRY_AFTER) if code in _WITH_RETRY_AFTER else None
    return APIError(status, code, detail, headers=headers, errors=errors)
