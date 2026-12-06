"""S10: a client that disconnects mid-turn or mid-save (design §10.2, §10.4)."""
from __future__ import annotations

import asyncio
import threading

import pytest

import backend.chat_service as chat_service
from p1_support import Gate, db_rows, end, new_session, say

pytestmark = pytest.mark.anyio


async def _idle(client):
    for _ in range(500):
        if client.app.state.runner.active == 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("turn never finished")


async def test_disconnect_mid_turn_completes_the_turn(client, fake_ollama, jarvis_logs):
    gate = Gate("late answer")
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    req = asyncio.create_task(client.post("/chat", json={"message": "q", "session_id": sid}))
    await gate.entered.wait()
    req.cancel()                                   # the HTTP handler is cancelled
    with pytest.raises(asyncio.CancelledError):
        await req
    assert client.app.state.session_locks.held(sid) == "turn"     # the turn still owns the lock
    gate.release.set()
    await _idle(client)
    view = (await client.get(f"/sessions/{sid}")).json()
    assert view["turns"] == 1 and view["messages"][1]["content"] == "late answer"
    assert client.app.state.session_locks.held(sid) is None
    assert client.app.state.chat_slots._value == 2
    assert "finished after the client left: ok" in jarvis_logs.text
    await say(client, sid, "next")                 # the session goes on normally


async def test_disconnect_mid_turn_that_fails_releases_everything(client, fake_ollama):
    gate = Gate(500)
    fake_ollama.chat_behaviour = {"qwen3:4b": gate, "llama3.2:3b": 500}
    sid = await new_session(client)
    req = asyncio.create_task(client.post("/chat", json={"message": "q", "session_id": sid}))
    await gate.entered.wait()
    req.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req
    gate.release.set()
    await _idle(client)
    assert (await client.get(f"/sessions/{sid}")).json()["turns"] == 0
    assert client.app.state.session_locks.held(sid) is None
    assert client.app.state.chat_slots._value == 2


async def test_disconnect_mid_save_still_commits_once(client, monkeypatch):
    real = chat_service.save_session
    hold, entered = threading.Event(), threading.Event()

    def slow(conn, *a):
        entered.set()
        assert hold.wait(10)
        return real(conn, *a)
    monkeypatch.setattr(chat_service, "save_session", slow)
    sid = await new_session(client)
    await say(client, sid, "keep me")
    await end(client, sid)
    req = asyncio.create_task(client.post(f"/sessions/{sid}/decision", json={"save": True}))
    while not entered.is_set():
        await asyncio.sleep(0.001)
    req.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req
    hold.set()
    await _idle(client)
    rows = await db_rows(client)
    assert len(rows["conversations"]) == 1 and [m[3] for m in rows["messages"]][0] == "keep me"
    assert (await client.get(f"/sessions/{sid}")).status_code == 404          # discarded after commit
    assert client.app.state.session_locks.held(sid) is None


async def test_shutdown_waits_for_a_running_turn(make_client, fake_ollama):
    gate = Gate("done")
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    async with make_client() as c:
        sid = await new_session(c)
        req = asyncio.create_task(c.post("/chat", json={"message": "q", "session_id": sid}))
        await gate.entered.wait()
        asyncio.get_running_loop().call_later(0.05, gate.release.set)
        runner = c.app.state.runner
    assert gate.release.is_set() and runner.active == 0
    assert (await req).status_code == 200
