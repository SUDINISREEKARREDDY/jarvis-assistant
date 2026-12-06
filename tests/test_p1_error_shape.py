"""S12: every P1 error code (design §7.2 + docs/P1_SESSION_API.md §4) follows P0's error shape,
carries its exact text and leaks nothing. Each code is produced by a real request."""
from __future__ import annotations

import sqlite3

import httpx
import pytest

import backend.chat_service as chat_service
from backend.errors import CATALOGUE
from backend.limits import MAX_TURNS_PER_SESSION
from p1_support import (db_path_in, decide, end, new_session, overflow_response, saved_conversation, say,
                        scripted)
from test_security import _assert_no_leak

pytestmark = pytest.mark.anyio
GH = "ghp_" + "Zq7Rk2Lm9Xw4Tn8Vb3Hc6Jd1Fg5Sy0Pa2Qe4"
LEAKS = ("Traceback", "sqlite", "OperationalError", "/Users/", "near-marker-77", GH)
WITH_ERRORS = {"invalid_request", "secret_detected"}
RETRY_AFTER = {"busy", "conversation_busy", "session_busy"}


async def _ended(c):
    sid = await new_session(c)
    await say(c, sid)
    await end(c, sid)
    return sid


async def p_invalid_request(c, **_):
    return await c.post("/chat", json={})


async def p_message_too_long(c, **_):
    return await c.post("/chat", json={"message": "x" * 8001})


async def p_forbidden_origin(c, **_):
    return await c.post("/sessions", json={}, headers={"Origin": "http://evil.example"})


async def p_invalid_cursor(c, **_):
    return await c.get("/conversations?cursor=!!")


async def p_secret_detected(c, **_):
    return await c.post("/memories", json={"content": f"token {GH}"})


async def p_context_overflow(c, fake_ollama, **_):
    fake_ollama.chat_behaviour["qwen3:4b"] = scripted(overflow_response(9000), overflow_response(9000))
    return await c.post("/chat", json={"message": "hi"})


async def p_conversation_not_found(c, **_):
    return await c.get(f"/conversations/{'f' * 32}")


async def p_memory_not_found(c, **_):
    return await c.get(f"/memories/{'f' * 32}")


async def p_session_not_found(c, **_):
    return await c.get(f"/sessions/{'f' * 32}")


async def p_conversation_busy(c, **_):
    cid = await saved_conversation(c)
    await new_session(c, cid)
    return await c.delete(f"/conversations/{cid}")


async def p_conversation_incomplete(c, **_):
    cid = await saved_conversation(c)

    def dangle(conn):
        conn.execute("DROP TRIGGER messages_alternate_roles")
        conn.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                     "VALUES (?, 'user', 'dangling', 9999999999999)", (cid,))
    await c.app.state.db.run(dangle)
    return await c.post("/sessions", json={"conversation_id": cid})


async def p_conversation_changed(c, **_):
    cid = await saved_conversation(c)
    sid = await new_session(c, cid)
    await say(c, sid)
    await end(c, sid)
    await c.app.state.db.run(lambda conn: conn.execute("DELETE FROM conversations WHERE id = ?", (cid,)))
    return await decide(c, sid, True)


async def p_memory_duplicate(c, **_):
    await c.post("/memories", json={"content": "same"})
    return await c.post("/memories", json={"content": "same"})


async def p_memory_limit_reached(c, **_):
    for i in range(50):
        await c.post("/memories", json={"content": f"m{i}"})
    return await c.post("/memories", json={"content": "one more"})


async def p_session_ended(c, **_):
    sid = await _ended(c)
    return await c.post("/chat", json={"message": "x", "session_id": sid})


async def p_session_not_ended(c, **_):
    sid = await new_session(c)
    await say(c, sid)
    return await decide(c, sid, True)


async def p_session_busy(c, **_):
    sid = await new_session(c)
    c.app.state.session_locks.try_acquire(sid, "turn")
    try:
        return await c.post("/chat", json={"message": "x", "session_id": sid})
    finally:
        c.app.state.session_locks.release(sid, "turn")


async def p_session_full(c, **_):
    sid = await new_session(c)
    await say(c, sid)
    s = c.app.state.sessions.get(sid)
    s.turns.extend([s.turns[0]] * (MAX_TURNS_PER_SESSION - 1))
    return await c.post("/chat", json={"message": "x", "session_id": sid})


async def p_busy(c, **_):
    slots = c.app.state.chat_slots
    for _ in range(c.app.state.settings.max_concurrent_chats):
        await slots.acquire()
    try:
        return await c.post("/chat", json={"message": "x"})
    finally:
        for _ in range(c.app.state.settings.max_concurrent_chats):
            slots.release()


async def p_too_many_sessions(c, **_):
    for _ in range(c.app.state.settings.max_sessions):
        await new_session(c)
    return await c.post("/sessions", json={})


async def p_internal_error(c, monkeypatch, **_):
    def boom(conn):
        raise RuntimeError("/Users/someone/secret near-marker-77")
    monkeypatch.setattr(chat_service, "load_memories", boom)
    return await c.post("/chat", json={"message": "x"})


async def p_storage_unavailable(c, monkeypatch, **_):
    def locked(conn):
        raise sqlite3.OperationalError("near-marker-77: database is locked")
    monkeypatch.setattr(chat_service, "load_memories", locked)
    return await c.post("/chat", json={"message": "x"})


PRODUCERS = {name[2:]: fn for name, fn in globals().items() if name.startswith("p_")}


def test_every_catalogued_code_has_a_producer():
    assert set(CATALOGUE) <= set(PRODUCERS), set(CATALOGUE) - set(PRODUCERS)


@pytest.mark.parametrize("code", sorted(PRODUCERS))
async def test_error_shape(make_client, fake_ollama, monkeypatch, tmp_path, code):
    async with make_client(db_path=db_path_in(tmp_path), raise_app_exceptions=False, max_sessions=3) as c:
        r = await PRODUCERS[code](c, fake_ollama=fake_ollama, monkeypatch=monkeypatch)
    body = r.json()
    assert body["code"] == code, r.text
    if code in CATALOGUE:
        assert (r.status_code, body["detail"]) == CATALOGUE[code]
    elif code == "message_too_long":
        assert r.status_code == 422 and body["detail"] == "Message is too long (maximum 8000 characters)."
    else:
        assert r.status_code == 422 and body["detail"] == "Invalid request."
    assert r.headers["content-type"] == "application/json"
    keys = {"detail", "code", "request_id"} | ({"errors"} if code in WITH_ERRORS else set())
    assert set(body) == keys
    assert len(body["request_id"]) == 16 and r.headers.get_list("x-request-id") == [body["request_id"]]
    assert ("retry-after" in r.headers) == (code in RETRY_AFTER)
    if code in RETRY_AFTER:
        assert r.headers["retry-after"] == "5"
    assert not any(h.lower().startswith("access-control-") for h in r.headers)
    _assert_no_leak(r)
    for marker in LEAKS:
        assert marker not in r.text


async def test_secret_detected_errors_entry(client):
    r = await client.patch(f"/memories/{'a' * 32}", json={"content": f"token {GH}"})
    assert r.json()["errors"] == [{"loc": ["body", "content"], "msg": "matched rule: github_token",
                                   "type": "secret_detected"}]


async def test_validation_errors_never_echo_input(client):
    marker = "echo-marker-5d1a"
    for r in (await client.post("/memories", json={"content": marker + "\nsecond line"}),
              await client.patch(f"/conversations/{'a' * 32}", json={"title": marker, "x": marker}),
              await client.post(f"/sessions/{'a' * 32}/decision", json={"save": marker})):
        assert r.status_code == 422 and marker not in r.text
