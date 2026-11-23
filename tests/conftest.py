"""Shared fixtures.

Unit tests never touch the real Ollama server or any network port: the app's
Ollama client gets an ``httpx.MockTransport`` (``FakeOllama``) and requests are
sent in-process through ``httpx.ASGITransport``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx
import pytest

from backend.config import Settings
from backend.main import create_app

BASE_URL = "http://127.0.0.1:8001"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeOllama:
    """Programmable stand-in for Ollama's HTTP API.

    ``chat_behaviour`` maps a model name to one of:
      * a string -> returned as the assistant content
      * an int   -> returned as that HTTP status with an error body
      * an Exception instance -> raised (simulates transport errors/timeouts)
      * a callable(request) -> returns an httpx.Response (may be async)
    """

    def __init__(self) -> None:
        self.chat_behaviour: Dict[str, Any] = {"qwen3:4b": "Hello from qwen", "llama3.2:3b": "Hello from llama"}
        self.tags: Any = {"models": [{"name": "qwen3:4b"}, {"name": "llama3.2:3b"}]}
        self.tags_error: Optional[Exception] = None
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            if self.tags_error is not None:
                raise self.tags_error
            if isinstance(self.tags, int):
                return httpx.Response(self.tags, json={"error": "boom"})
            return httpx.Response(200, json=self.tags)
        if request.url.path == "/api/chat":
            payload = json.loads(request.content)
            self.calls.append(payload)
            behaviour = self.chat_behaviour.get(payload["model"], 404)
            if callable(behaviour):
                result = behaviour(request)
                if asyncio.iscoroutine(result):
                    result = await result
                return result
            if isinstance(behaviour, Exception):
                raise behaviour
            if isinstance(behaviour, int):
                return httpx.Response(
                    behaviour,
                    json={"error": "internal detail /Users/secret/path model 'x' not found"},
                )
            return httpx.Response(200, json={"message": {"role": "assistant", "content": behaviour}})
        return httpx.Response(404)

    @property
    def models_called(self) -> List[str]:
        return [c["model"] for c in self.calls]


@pytest.fixture
def fake_ollama() -> FakeOllama:
    return FakeOllama()


@pytest.fixture
def settings() -> Settings:
    return Settings()


@pytest.fixture
def make_client(fake_ollama: FakeOllama) -> Callable[..., Any]:
    """Factory: ``async with make_client(**setting_overrides) as client: ...``"""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _make(settings: Optional[Settings] = None, *, base_url: str = BASE_URL,
                    raise_app_exceptions: bool = True, **overrides: Any) -> AsyncIterator[httpx.AsyncClient]:
        cfg = replace(settings or Settings(), **overrides)
        app = create_app(cfg, transport=httpx.MockTransport(fake_ollama))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
            async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
                client.app = app  # type: ignore[attr-defined]
                yield client

    return _make


@pytest.fixture
async def client(make_client: Callable[..., Any]) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client() as c:
        yield c


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        return "\n".join(r.getMessage() for r in self.records)


@pytest.fixture
def jarvis_logs() -> Any:
    """Capture everything logged under the ``jarvis`` logger (which does not propagate)."""
    from backend.main import _RequestIDFilter

    handler = _ListHandler()
    handler.addFilter(_RequestIDFilter())  # same filter the production handler uses
    logger = logging.getLogger("jarvis")
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(old_level)
