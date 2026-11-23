"""Error paths: status codes, model fallback rules and the concurrency cap."""
import asyncio

import httpx
import pytest

pytestmark = pytest.mark.anyio


async def test_ollama_down_returns_503_without_fallback(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = httpx.ConnectError("refused")
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 503
    assert r.json()["code"] == "ollama_unavailable"
    assert fake_ollama.models_called == ["qwen3:4b"]  # backup lives on the same server: no retry


async def test_connect_timeout_is_unavailable(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = httpx.ConnectTimeout("slow connect")
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 503


async def test_read_timeout_returns_504_without_fallback(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = httpx.ReadTimeout("slow")
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 504
    assert r.json()["code"] == "ollama_timeout"
    assert fake_ollama.models_called == ["qwen3:4b"]  # don't double the user's wait


async def test_missing_primary_falls_back(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = 404
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 200
    assert r.json() == {"assistant": "JARVIS", "response": "Hello from llama", "model": "llama3.2:3b"}
    assert fake_ollama.models_called == ["qwen3:4b", "llama3.2:3b"]


async def test_primary_server_error_falls_back(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = 500
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 200 and r.json()["model"] == "llama3.2:3b"


@pytest.mark.parametrize("bad", [
    lambda req: httpx.Response(200, content=b"not json"),
    lambda req: httpx.Response(200, json={"unexpected": True}),
    lambda req: httpx.Response(200, json={"message": {"content": 42}}),
    lambda req: httpx.Response(200, json={"message": {"content": "<think>only reasoning</think>"}}),
    lambda req: httpx.Response(200, json={"message": {"content": "   "}}),
])
async def test_unusable_primary_response_falls_back(client, fake_ollama, bad):
    fake_ollama.chat_behaviour["qwen3:4b"] = bad
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 200 and r.json()["model"] == "llama3.2:3b"


async def test_both_models_missing(client, fake_ollama):
    fake_ollama.chat_behaviour = {}
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 502
    assert r.json()["code"] == "model_not_found"
    assert fake_ollama.models_called == ["qwen3:4b", "llama3.2:3b"]


async def test_fallback_failure_reports_fallback_error(client, fake_ollama):
    fake_ollama.chat_behaviour = {"qwen3:4b": 500, "llama3.2:3b": httpx.ConnectError("x")}
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 503


async def test_fallback_disabled(make_client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = 404
    async with make_client(fallback_model=None) as c:
        r = await c.post("/chat", json={"message": "hi"})
    assert r.status_code == 502
    assert fake_ollama.models_called == ["qwen3:4b"]


async def test_concurrency_cap_returns_429(make_client, fake_ollama):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(request):
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"message": {"content": "done"}})

    fake_ollama.chat_behaviour["qwen3:4b"] = slow
    async with make_client(max_concurrent_chats=1) as c:
        first = asyncio.create_task(c.post("/chat", json={"message": "one"}))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            # Without the cap this request would block on the slow fake model.
            second = await asyncio.wait_for(c.post("/chat", json={"message": "two"}), 5)
        finally:
            release.set()
        assert second.status_code == 429
        assert second.json()["code"] == "busy"
        assert second.headers["retry-after"] == "5"
        release.set()
        assert (await first).status_code == 200
        # Slot is released afterwards.
        fake_ollama.chat_behaviour["qwen3:4b"] = "again"
        assert (await c.post("/chat", json={"message": "three"})).status_code == 200


async def test_slot_released_after_error(make_client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = httpx.ConnectError("x")
    async with make_client(max_concurrent_chats=1) as c:
        assert (await c.post("/chat", json={"message": "a"})).status_code == 503
        fake_ollama.chat_behaviour["qwen3:4b"] = "ok"
        assert (await c.post("/chat", json={"message": "b"})).status_code == 200


async def test_method_not_allowed_is_json(client):
    r = await client.get("/chat")
    assert r.status_code == 405
    assert r.json()["code"] == "method_not_allowed"


async def test_fallback_timeout_returns_504(client, fake_ollama):
    fake_ollama.chat_behaviour = {"qwen3:4b": 404, "llama3.2:3b": httpx.ReadTimeout("slow")}
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 504
    assert fake_ollama.models_called == ["qwen3:4b", "llama3.2:3b"]


@pytest.mark.parametrize("exc", [httpx.WriteTimeout("w"), httpx.PoolTimeout("p")])
async def test_other_timeouts_return_504(client, fake_ollama, exc):
    fake_ollama.chat_behaviour["qwen3:4b"] = exc
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 504


@pytest.mark.parametrize("exc", [httpx.RemoteProtocolError("dropped"), httpx.ReadError("reset")])
async def test_broken_connection_is_unavailable(client, fake_ollama, exc):
    fake_ollama.chat_behaviour["qwen3:4b"] = exc
    r = await client.post("/chat", json={"message": "hi"})
    assert r.status_code == 503
    assert fake_ollama.models_called == ["qwen3:4b"]
