"""Failure handling over REAL loopback sockets (no mocked transport).

The other suites swap Ollama for an in-memory MockTransport, which cannot
exercise real timeouts or refused connections. Here the app's genuine httpx
client talks to tiny throw-away servers bound to 127.0.0.1 on ephemeral ports,
so these prove the configured timeouts and error mapping work end to end.
Nothing here touches Ollama, port 8000 or port 8001.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, Dict, Optional, Tuple

import httpx
import pytest

from backend.config import Settings
from backend.main import create_app

pytestmark = pytest.mark.anyio


def _closed_port() -> int:
    """A loopback port with nothing listening (bound briefly, then released)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


Handler = Callable[[str, str, bytes], Optional[Tuple[int, Dict]]]


@asynccontextmanager
async def fake_server(handler: Handler, *, hang: bool = False, drop: bool = False) -> AsyncIterator[int]:
    """Minimal HTTP/1.1 server. ``handler(method, path, body) -> (status, json)``."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            length = 0
            for line in lines[1:]:
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            body = await reader.readexactly(length) if length else b""
            if drop:
                return  # close without replying
            if hang:
                await asyncio.sleep(3600)
            status, payload = handler(method, path, body)
            data = json.dumps(payload).encode()
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        # Cancel hanging handlers so the test does not wait an hour.
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task() and getattr(task.get_coro(), "__name__", "") == "serve":
                task.cancel()


@asynccontextmanager
async def jarvis(port: int, **overrides) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(ollama_url=f"http://127.0.0.1:{port}", **overrides)
    app = create_app(settings)  # no transport override: the real network client
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8001", timeout=30) as c:
            yield c


def _ollama_like(models: Dict[str, Tuple[int, Dict]]) -> Handler:
    def handler(method: str, path: str, body: bytes):
        if path == "/api/tags":
            return 200, {"models": [{"name": m} for m, (s, _) in models.items() if s == 200]}
        model = json.loads(body)["model"]
        return models.get(model, (404, {"error": f"model '{model}' not found"}))
    return handler


# --- Ollama unavailable ------------------------------------------------------ #
async def test_chat_when_nothing_listens_returns_503():
    async with jarvis(_closed_port()) as c:
        started = time.monotonic()
        r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code == 503
    assert r.json()["code"] == "ollama_unavailable"
    assert time.monotonic() - started < 5  # refused fast, not stuck on a timeout


async def test_health_when_nothing_listens_returns_503():
    async with jarvis(_closed_port()) as c:
        r = await c.get("/health")
    assert r.status_code == 503
    assert r.json()["ollama"] == "unreachable"


async def test_connection_dropped_mid_request_returns_503():
    async with fake_server(lambda *a: (200, {}), drop=True) as port:
        async with jarvis(port) as c:
            r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code == 503


# --- Timeouts ---------------------------------------------------------------- #
async def test_real_read_timeout_returns_504_promptly():
    async with fake_server(lambda *a: (200, {}), hang=True) as port:
        async with jarvis(port, request_timeout=1.0) as c:
            started = time.monotonic()
            r = await c.post("/chat", json={"message": "hi"})
            elapsed = time.monotonic() - started
    assert r.status_code == 504
    assert r.json()["code"] == "ollama_timeout"
    assert 0.9 <= elapsed < 3.0, elapsed  # the configured timeout is what fired, once (no fallback retry)


async def test_real_health_timeout_reports_unavailable():
    async with fake_server(lambda *a: (200, {}), hang=True) as port:
        async with jarvis(port, health_timeout=0.5) as c:
            started = time.monotonic()
            r = await c.get("/health")
            elapsed = time.monotonic() - started
    assert r.status_code == 503
    assert elapsed < 2.0, elapsed


# --- Primary failure and fallback over real HTTP ----------------------------- #
@pytest.mark.parametrize("primary_status", [404, 500])
async def test_real_http_fallback(primary_status):
    handler = _ollama_like({
        "qwen3:4b": (primary_status, {"error": "secret internal detail"}),
        "llama3.2:3b": (200, {"message": {"role": "assistant", "content": "from backup"}}),
    })
    async with fake_server(handler) as port:
        async with jarvis(port) as c:
            r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code == 200
    assert r.json() == {"assistant": "JARVIS", "response": "from backup", "model": "llama3.2:3b"}


async def test_real_http_both_models_fail_is_safe():
    handler = _ollama_like({
        "qwen3:4b": (500, {"error": "CUDA OOM at /Users/secret/.ollama/blob"}),
        "llama3.2:3b": (500, {"error": "CUDA OOM at /Users/secret/.ollama/blob"}),
    })
    async with fake_server(handler) as port:
        async with jarvis(port) as c:
            r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code == 502
    assert set(r.json()) == {"detail", "code", "request_id"}
    assert "secret" not in r.text and "OOM" not in r.text and str(port) not in r.text


async def test_real_health_degraded():
    handler = _ollama_like({"llama3.2:3b": (200, {})})
    async with fake_server(handler) as port:
        async with jarvis(port) as c:
            r = await c.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
