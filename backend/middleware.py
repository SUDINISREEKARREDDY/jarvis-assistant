"""Pure-ASGI middleware: request IDs, request logging and request-body size limits.

Pure ASGI (not BaseHTTPMiddleware) so the body limit can count bytes as they
stream in, which also covers chunked requests that send no Content-Length.
"""
from __future__ import annotations

import contextvars
import logging
import secrets
import time
from typing import Any, Callable, Dict

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
access_logger = logging.getLogger("jarvis.access")


class BodyTooLarge(HTTPException):
    """Raised mid-stream when a request body exceeds the limit.

    It subclasses Starlette's HTTPException on purpose: FastAPI re-raises
    HTTPExceptions raised while reading the body (instead of turning them into a
    generic 400), so the client receives a proper 413.
    """

    def __init__(self) -> None:
        super().__init__(status_code=413, detail="Request body is too large.")


class RequestIDMiddleware:
    """Gives every request a random ID, returns it as X-Request-ID and logs the request.

    The ID is generated server-side (client-supplied IDs are ignored) so it can
    never be used to inject text into the logs. The log line records method,
    path (without query string), status and duration only, never bodies.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = secrets.token_hex(8)
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status: Dict[str, Any] = {"code": 500}

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            access_logger.info(
                "%s %s -> %d (%.0f ms)",
                scope.get("method", "-"),
                scope.get("path", "-"),
                status["code"],
                (time.perf_counter() - started) * 1000,
            )
            request_id_var.reset(token)


class BodySizeLimitMiddleware:
    """Rejects request bodies larger than ``max_bytes`` with 413.

    Checks the declared Content-Length up front and also counts the bytes that
    actually arrive, so a missing or false Content-Length cannot bypass it.
    """

    def __init__(self, app: ASGIApp, max_bytes: int, error_response: Callable[..., Any]) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.error_response = error_response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                declared = value
                break
        if declared is not None:
            try:
                length = int(declared)
                if length < 0:
                    raise ValueError
            except ValueError:
                await self.error_response(scope, 400, "invalid_content_length",
                                          "Invalid Content-Length header.")(scope, receive, send)
                return
            if length > self.max_bytes:
                await self.error_response(scope, 413, "payload_too_large",
                                          "Request body is too large.")(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            # Only reached if the exception escaped the app's own handlers.
            if response_started:
                raise
            await self.error_response(scope, 413, "payload_too_large",
                                      "Request body is too large.")(scope, receive, send)
