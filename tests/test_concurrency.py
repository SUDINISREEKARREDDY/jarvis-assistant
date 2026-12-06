"""S10: per-session turn lock, chat slots, conversation lock (design §10.1–10.2, §10.5)."""
from __future__ import annotations

import asyncio
import threading

import httpx
import pytest

from backend.concurrency import KeyedGate
from p1_support import Gate, end, new_session, saved_conversation, say

pytestmark = pytest.mark.anyio


async def _start_turn(client, sid, message="slow"):
    return asyncio.create_task(client.post("/chat", json={"message": message, "session_id": sid}))


async def test_second_turn_in_same_session_is_409(client, fake_ollama):
    gate = Gate()
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    first = await _start_turn(client, sid)
    await gate.entered.wait()
    r = await client.post("/chat", json={"message": "again", "session_id": sid})
    assert r.status_code == 409 and r.json()["code"] == "session_busy"
    assert r.headers["retry-after"] == "5"
    assert gate.calls == 1                                    # no second Ollama call
    r = await client.post(f"/sessions/{sid}/end")
    assert r.status_code == 409 and r.json()["code"] == "session_busy"
    # reads keep working during the turn
    assert (await client.get(f"/sessions/{sid}")).json()["turns"] == 0
    gate.release.set()
    assert (await first).status_code == 200
    assert (await client.get(f"/sessions/{sid}")).json()["turns"] == 1
    assert (await end(client, sid))["state"] == "ended"


async def test_two_sessions_run_together_third_gets_429(client, fake_ollama):
    gate = Gate()
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    a = await new_session(client)
    b = await new_session(client)
    c = await new_session(client)
    ta = await _start_turn(client, a)
    await gate.entered.wait()
    tb = await _start_turn(client, b)
    while gate.calls < 2:
        await asyncio.sleep(0)
    r = await client.post("/chat", json={"message": "x", "session_id": c})
    assert r.status_code == 429 and r.json()["code"] == "busy" and r.headers["retry-after"] == "5"
    r = await client.post("/chat", json={"message": "p0 style"})
    assert r.status_code == 429
    assert client.app.state.session_locks.held(c) is None     # the refused turn took no lock
    gate.release.set()
    assert (await ta).status_code == 200 and (await tb).status_code == 200
    await say(client, c)


async def test_single_slot_like_p0(make_client, fake_ollama):
    gate = Gate()
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    async with make_client(max_concurrent_chats=1) as c:
        sid = await new_session(c)
        t = await _start_turn(c, sid)
        await gate.entered.wait()
        other = await new_session(c)
        assert (await c.post("/chat", json={"message": "x", "session_id": other})).status_code == 429
        gate.release.set()
        assert (await t).status_code == 200


@pytest.mark.parametrize("behaviour", [500, httpx.ConnectError("x"), httpx.ReadTimeout("x"), "ok"])
async def test_lock_and_slot_released_after_every_outcome(client, fake_ollama, behaviour):
    fake_ollama.chat_behaviour = {"qwen3:4b": behaviour, "llama3.2:3b": behaviour}
    sid = await new_session(client)
    await client.post("/chat", json={"message": "x", "session_id": sid})
    await client.post("/chat", json={"message": "x"})
    st = client.app.state
    assert st.session_locks.held(sid) is None and len(st.session_locks) == 0
    assert st.chat_slots._value == st.settings.max_concurrent_chats
    assert st.runner.active == 0


async def test_session_lock_released_when_storage_read_fails(client, monkeypatch):
    import sqlite3

    import backend.chat_service as cs

    def broken(conn):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(cs, "load_memories", broken)
    sid = await new_session(client)
    r = await client.post("/chat", json={"message": "x", "session_id": sid})
    assert r.status_code == 503 and r.json()["code"] == "storage_unavailable"
    assert client.app.state.session_locks.held(sid) is None
    assert client.app.state.chat_slots._value == 2


async def test_conversation_lock_held_by_open_session(client):
    cid = await saved_conversation(client)
    sid = await new_session(client, cid)
    assert client.app.state.gate.held(cid) == "session"
    r = await client.post("/sessions", json={"conversation_id": cid})
    assert r.status_code == 409 and r.json()["code"] == "conversation_busy"
    await say(client, sid)
    await end(client, sid)
    assert client.app.state.gate.held(cid) == "session"      # still open until decided
    await client.post(f"/sessions/{sid}/decision", json={"save": True})
    assert client.app.state.gate.held(cid) is None


async def test_concurrent_decisions_one_wins(client, monkeypatch):
    import backend.chat_service as cs
    real = cs.save_session
    hold = threading.Event()
    entered = threading.Event()

    def slow(conn, *a):
        entered.set()
        assert hold.wait(10)
        return real(conn, *a)
    monkeypatch.setattr(cs, "save_session", slow)
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    first = asyncio.create_task(client.post(f"/sessions/{sid}/decision", json={"save": True}))
    while not entered.is_set():
        await asyncio.sleep(0.001)
    r = await client.post(f"/sessions/{sid}/decision", json={"save": False})
    assert r.status_code == 409 and r.json()["code"] == "session_busy"
    hold.set()
    assert (await first).json()["saved"] is True
    assert (await client.post(f"/sessions/{sid}/decision", json={"save": True})).status_code == 404


async def test_request_id_in_logs_written_by_the_turn_task(client, jarvis_logs):
    sid = await new_session(client)
    r = await client.post("/chat", json={"message": "x", "session_id": sid})
    rid = r.headers["x-request-id"]
    chat_ok = [rec for rec in jarvis_logs.records if rec.getMessage().startswith("chat ok")]
    assert chat_ok and chat_ok[-1].request_id == rid


async def test_slot_acquire_does_not_suspend(client):
    """P0 pattern: the semaphore is checked, then acquired with no await in between, so
    acquire() returns without yielding to another task."""
    slots = client.app.state.chat_slots
    ran = []

    async def sentinel():
        ran.append(True)
    t = asyncio.create_task(sentinel())
    assert not slots.locked()
    await slots.acquire()
    assert ran == []                        # the sentinel never got a chance to run
    slots.release()
    await t


async def test_gate_rejects_foreign_thread():
    gate = KeyedGate()
    errors = []

    def worker():
        for fn in (lambda: gate.try_acquire("x", "turn"), lambda: gate.release("x", "turn"),
                   lambda: gate.held("x")):
            try:
                fn()
            except AssertionError:
                errors.append(True)
    th = threading.Thread(target=worker)
    th.start()
    th.join()
    assert errors == [True, True, True]


def test_gate_release_must_match():
    gate = KeyedGate()
    assert gate.try_acquire("c", "session")
    assert not gate.try_acquire("c", "delete")
    with pytest.raises(AssertionError):
        gate.release("c", "delete")
