"""The existing chat contract keeps working, plus reasoning stripping and the shared client."""
import pytest

from backend.ollama_service import strip_reasoning

pytestmark = pytest.mark.anyio


async def test_root_unchanged(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert r.json() == {"assistant": "JARVIS", "status": "online"}


async def test_chat_contract_preserved(client, fake_ollama):
    r = await client.post("/chat", json={"message": "Hi"})
    assert r.status_code == 200
    body = r.json()
    assert body["assistant"] == "JARVIS"
    assert body["response"] == "Hello from qwen"
    assert body["model"] == "qwen3:4b"


async def test_payload_sent_to_ollama(client, fake_ollama):
    await client.post("/chat", json={"message": "  padded question  "})
    (call,) = fake_ollama.calls
    assert call["model"] == "qwen3:4b"
    assert call["stream"] is False and call["think"] is False
    assert call["messages"][0]["role"] == "system"
    assert call["messages"][1] == {"role": "user", "content": "padded question"}


async def test_reasoning_removed_from_answer(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = "<think>secret plan</think>\n\nThe answer is 4."
    r = await client.post("/chat", json={"message": "2+2?"})
    assert r.json()["response"] == "The answer is 4."


@pytest.mark.parametrize("raw,expected", [
    ("plain", "plain"),
    ("<think>a</think>b", "b"),
    ("<THINK>a</THINK> b ", "b"),
    ("reasoning without opener</think>final", "final"),
    ("<think>a</think>x<think>b</think>y", "xy"),
    ("<think>never closed", ""),
    ("İstanbul</think>ok", "ok"),
])
def test_strip_reasoning(raw, expected):
    assert strip_reasoning(raw) == expected


async def test_unicode_message_ok(client, fake_ollama):
    r = await client.post("/chat", json={"message": "నమస్తే 👋 — ¿qué tal?\nline two\ttab"})
    assert r.status_code == 200
    assert fake_ollama.calls[0]["messages"][1]["content"] == "నమస్తే 👋 — ¿qué tal?\nline two\ttab"


async def test_shared_http_client_reused_and_closed(make_client):
    async with make_client() as c:
        service = c.app.state.ollama
        first = service.client
        await c.post("/chat", json={"message": "one"})
        await c.post("/chat", json={"message": "two"})
        assert service.client is first
        assert not first.is_closed
    assert first.is_closed


async def test_unknown_route_returns_json_404(client):
    r = await client.get("/nope")
    assert r.status_code == 404
    assert r.json()["code"] == "not_found"
