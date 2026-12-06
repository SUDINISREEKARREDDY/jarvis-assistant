"""OriginGuard: refuse cross-site state-changing requests (design §7.1, revision 4 Part B).

Pure ASGI. Order: RequestID → TrustedHost → OriginGuard → BodySizeLimit → routes,
so a cross-site request is refused before its body is read.

* Applies to every method except GET, HEAD and OPTIONS.
* ``Origin`` must match exactly one of the three loopback origins on the
  configured port. ``Origin: null`` is always refused.
* Without ``Origin``, a ``Sec-Fetch-Site`` header must be ``same-origin`` or
  ``none`` (``same-site`` is refused: another localhost port is same-site).
* A request with neither header is allowed (curl, scripts, tests).
* More than one copy of either header is refused.
* The header value is never logged (the sender controls it); only a reason code.
* No CORS headers are ever sent, so browser preflights fail.
* Non-HTTP connections are passed through (a future WebSocket must check Origin itself).
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from backend.errors import CATALOGUE

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
security_log = logging.getLogger("jarvis.security")


class OriginGuard:
    def __init__(self, app: ASGIApp, port: int, error_response: Callable[..., Any]) -> None:
        self.app = app
        self.allowed = {f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"}
        self.error_response = error_response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers", [])
        origins = [v for k, v in headers if k == b"origin"]
        fetch = [v for k, v in headers if k == b"sec-fetch-site"]
        reason = None
        if len(origins) > 1 or len(fetch) > 1:
            reason = "multiple"
        elif origins:
            o = origins[0].decode("latin-1")
            if o not in self.allowed:                      # exact match; "null" never allowed
                reason = "null" if o == "null" else "foreign"
        elif fetch and fetch[0] not in (b"same-origin", b"none"):
            reason = "fetch_site"
        if reason:
            security_log.warning("cross-site request rejected method=%s reason=%s",
                                 scope["method"], reason)
            status, detail = CATALOGUE["forbidden_origin"]
            await self.error_response(scope, status, "forbidden_origin", detail)(scope, receive, send)
            return
        await self.app(scope, receive, send)
