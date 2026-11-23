"""End-to-end against the real local Ollama (skipped if it is not running).

These run the app in-process (no port is opened) but talk to the real
Ollama at 127.0.0.1:11434 with the real models. Run only these with:
    .venv/bin/python -m pytest -m integration
"""
import httpx
import pytest

from backend.config import Settings
from backend.main import create_app

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


def _ollama_up() -> bool:
    try:
        return httpx.get("http://127.0.0.1:11434/api/version", timeout=2, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


skip_if_down = pytest.mark.skipif(not _ollama_up(), reason="Ollama is not running on 127.0.0.1:11434")


@skip_if_down
async def test_real_health():
    app = create_app(Settings())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8001") as c:
            r = await c.get("/health")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"


@skip_if_down
@pytest.mark.parametrize("primary,fallback", [("qwen3:4b", "llama3.2:3b"), ("llama3.2:3b", None)])
async def test_real_chat_each_model(primary, fallback):
    app = create_app(Settings(primary_model=primary, fallback_model=fallback, request_timeout=120))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8001", timeout=150) as c:
            r = await c.post("/chat", json={"message": "Reply with exactly the word: pong"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["model"] == primary
    assert "pong" in body["response"].lower()
    assert "<think>" not in body["response"].lower()


@skip_if_down
async def test_real_fallback_when_primary_missing():
    app = create_app(Settings(primary_model="jarvis-test-missing:1b", fallback_model="llama3.2:3b",
                              request_timeout=120))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1:8001", timeout=150) as c:
            r = await c.post("/chat", json={"message": "Say hi in one word."})
    assert r.status_code == 200, r.text
    assert r.json()["model"] == "llama3.2:3b"
