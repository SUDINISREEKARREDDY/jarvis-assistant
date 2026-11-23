"""GET /health reports Ollama reachability and model availability."""
import httpx
import pytest

pytestmark = pytest.mark.anyio


async def test_health_ok(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "ollama": "reachable",
        "models": {
            "primary": {"name": "qwen3:4b", "installed": True},
            "fallback": {"name": "llama3.2:3b", "installed": True},
        },
    }


async def test_health_degraded_when_only_fallback(client, fake_ollama):
    fake_ollama.tags = {"models": [{"name": "llama3.2:3b"}]}
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert r.json()["models"]["primary"]["installed"] is False


async def test_health_ok_when_fallback_missing(client, fake_ollama):
    fake_ollama.tags = {"models": [{"name": "qwen3:4b"}]}
    r = await client.get("/health")
    assert r.json()["status"] == "ok"
    assert r.json()["models"]["fallback"]["installed"] is False


async def test_health_unavailable_when_no_models(client, fake_ollama):
    fake_ollama.tags = {"models": []}
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "unavailable"
    assert r.json()["ollama"] == "reachable"


async def test_health_unavailable_when_ollama_down(client, fake_ollama):
    fake_ollama.tags_error = httpx.ConnectError("refused")
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json()["ollama"] == "unreachable"


@pytest.mark.parametrize("tags", [500, {"nope": []}, {"models": "x"}, {"models": [{"no_name": 1}]}])
async def test_health_handles_malformed_tags(client, fake_ollama, tags):
    fake_ollama.tags = tags
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json()["status"] == "unavailable"


async def test_latest_tag_normalised(make_client, fake_ollama):
    fake_ollama.tags = {"models": [{"name": "mistral:latest"}]}
    async with make_client(primary_model="mistral", fallback_model=None) as c:
        r = await c.get("/health")
    assert r.json()["status"] == "ok"
    assert r.json()["models"]["fallback"] is None


async def test_health_bypasses_chat_concurrency_cap(make_client):
    async with make_client(max_concurrent_chats=1) as c:
        await c.app.state.chat_slots.acquire()
        assert (await c.get("/health")).status_code == 200
