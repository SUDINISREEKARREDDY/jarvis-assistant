"""S10: a P0 client (``{"message": ...}`` only) sees exactly what it saw before P1."""
from __future__ import annotations

import pytest

from p1_support import db_path_in, db_rows, raw_bytes

pytestmark = pytest.mark.anyio


async def test_p0_request_gets_p0_response(client):
    r = await client.post("/chat", json={"message": "Hello"})
    assert r.status_code == 200
    assert r.json() == {"assistant": "JARVIS", "response": "Hello from qwen", "model": "qwen3:4b"}
    assert r.headers["x-request-id"]


async def test_p0_payload_to_ollama_has_no_history(client, fake_ollama):
    await client.post("/chat", json={"message": "one"})
    await client.post("/chat", json={"message": "two"})
    msgs = fake_ollama.calls[-1]["messages"]
    assert [m["role"] for m in msgs] == ["system", "user"] and msgs[1]["content"] == "two"


async def test_many_p0_calls_never_hit_session_limits(make_client):
    async with make_client(max_sessions=1) as c:
        for i in range(25):
            assert (await c.post("/chat", json={"message": f"m{i}"})).status_code == 200
        assert len(c.app.state.sessions) == 0
        assert (await c.post("/sessions", json={})).status_code == 201


async def test_p0_calls_store_nothing(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        before = raw_bytes(path)
        await c.post("/chat", json={"message": "p0 marker 8f3a"})
        assert raw_bytes(path) == before
        assert await db_rows(c) == {"conversations": [], "messages": [], "memories": []}


@pytest.mark.parametrize("body,code", [
    ({}, "invalid_request"), ({"message": ""}, "invalid_request"), ({"message": "   "}, "invalid_request"),
    ({"message": 5}, "invalid_request"), ({"message": "x", "extra": 1}, "invalid_request"),
    ({"message": "x", "session_id": None}, None),
])
async def test_p0_validation_unchanged(client, body, code):
    r = await client.post("/chat", json=body)
    if code is None:
        assert r.status_code == 200 and set(r.json()) == {"assistant", "response", "model"}
    else:
        assert r.status_code == 422 and r.json()["code"] == code


async def test_root_and_health_unchanged(client):
    assert (await client.get("/")).json() == {"assistant": "JARVIS", "status": "online"}
    r = await client.get("/health")
    assert set(r.json()) >= {"status"}


async def test_p0_error_shape(client, fake_ollama):
    fake_ollama.chat_behaviour = {"qwen3:4b": 500, "llama3.2:3b": 500}
    r = await client.post("/chat", json={"message": "x"})
    assert r.status_code == 502 and set(r.json()) == {"detail", "code", "request_id"}
