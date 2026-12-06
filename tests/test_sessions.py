"""S10: the session lifecycle and every session endpoint (docs/P1_SESSION_API.md §2–§5)."""
from __future__ import annotations

import re

import pytest

from backend.errors import CATALOGUE
from backend.limits import MAX_TURNS_PER_SESSION
from p1_support import (SAVE_QUESTION, FakeClock, db_rows, decide, end, new_session, saved_conversation,
                        say)

pytestmark = pytest.mark.anyio
HEX32 = re.compile(r"^[0-9a-f]{32}$")


def err(r, code):
    assert r.status_code == CATALOGUE[code][0], r.text
    body = r.json()
    assert body["code"] == code and body["detail"] == CATALOGUE[code][1]
    return body


# ------------------------------------------------------------------ POST /sessions
async def test_create_session(client):
    clock = FakeClock()
    client.app.state.clock = clock
    r = await client.post("/sessions", json={})
    assert r.status_code == 201
    body = r.json()
    assert HEX32.match(body["session_id"])
    assert body == {"session_id": body["session_id"], "state": "active", "conversation_id": None,
                    "resumed": False, "turns": 0, "expires_in_seconds": 1800}


async def test_session_ids_are_unique_and_random(client):
    ids = {await new_session(client) for _ in range(20)}
    assert len(ids) == 20 and all(HEX32.match(i) for i in ids)


@pytest.mark.parametrize("body", [None, [], "x", {"conversation_id": "ABC"}, {"conversation_id": 5},
                                  {"conversation_id": "a" * 31}, {"other": 1}])
async def test_create_session_rejects_bad_bodies(client, body):
    if body is None:
        r = await client.post("/sessions")
    else:
        r = await client.post("/sessions", json=body)
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    assert len(client.app.state.sessions) == 0


async def test_form_body_rejected(client):
    r = await client.post("/sessions", data={"conversation_id": "a" * 32})
    assert r.status_code == 422


async def test_unknown_conversation_is_404(client):
    err(await client.post("/sessions", json={"conversation_id": "f" * 32}), "conversation_not_found")
    assert len(client.app.state.sessions) == 0
    assert client.app.state.gate.held("f" * 32) is None


async def test_too_many_sessions(make_client):
    async with make_client(max_sessions=2) as c:
        await new_session(c)
        await new_session(c)
        err(await c.post("/sessions", json={}), "too_many_sessions")
        assert len(c.app.state.sessions) == 2


async def test_expired_sessions_free_capacity(make_client):
    async with make_client(max_sessions=1, session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        await new_session(c)
        clock.advance(61)
        await new_session(c)                                   # the idle one was swept first


# ------------------------------------------------------------------ chat within a session
async def test_chat_in_session_full_response(client, fake_ollama):
    sid = await new_session(client)
    body = await say(client, sid, "Hi")
    assert body == {"assistant": "JARVIS", "response": "Hello from qwen", "model": "qwen3:4b",
                    "session_id": sid, "turn": 1, "finish_reason": "stop", "redacted": False,
                    "context": {"history_messages": 0, "history_messages_omitted": 0, "memories": 0,
                                "retried": False}}
    body = await say(client, sid, "again")
    assert body["turn"] == 2 and body["context"]["history_messages"] == 2
    # The second request carried the first turn as history.
    msgs = fake_ollama.calls[1]["messages"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
    assert msgs[1]["content"] == "Hi" and msgs[2]["content"] == "Hello from qwen"


async def test_unknown_or_malformed_session_id(client):
    err(await client.post("/chat", json={"message": "x", "session_id": "0" * 32}), "session_not_found")
    r = await client.post("/chat", json={"message": "x", "session_id": "XYZ"})
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    r = await client.get("/sessions/not-an-id")
    assert r.status_code == 422


async def test_chat_after_end_is_409(client, fake_ollama):
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    calls = len(fake_ollama.calls)
    err(await client.post("/chat", json={"message": "more", "session_id": sid}), "session_ended")
    assert len(fake_ollama.calls) == calls


async def test_session_full(client, fake_ollama):
    sid = await new_session(client)
    s = client.app.state.sessions.get(sid)
    from backend.secret_scanner import redact
    from backend.storage.repositories import SavedTurn
    t = SavedTurn(redact("q")[0], redact("a")[0], False, False, "qwen3:4b", "stop", None, None, 1, 2)
    s.turns.extend([t] * MAX_TURNS_PER_SESSION)
    calls = len(fake_ollama.calls)
    err(await client.post("/chat", json={"message": "one more", "session_id": sid}), "session_full")
    assert len(fake_ollama.calls) == calls
    assert MAX_TURNS_PER_SESSION == 200


async def test_failed_turn_is_not_added(client, fake_ollama):
    sid = await new_session(client)
    await say(client, sid, "first")
    fake_ollama.chat_behaviour = {"qwen3:4b": 500, "llama3.2:3b": 500}
    r = await client.post("/chat", json={"message": "fails", "session_id": sid})
    assert r.status_code == 502
    view = (await client.get(f"/sessions/{sid}")).json()
    assert view["turns"] == 1 and [m["content"] for m in view["messages"]] == ["first", "Hello from qwen"]
    assert client.app.state.session_locks.held(sid) is None
    assert not client.app.state.chat_slots.locked()


# ------------------------------------------------------------------ GET /sessions/{id}
async def test_get_session_restores_the_unsaved_transcript(client):
    clock = FakeClock()
    client.app.state.clock = clock
    sid = await new_session(client)
    await say(client, sid, "remember the heron")
    clock.advance(100)
    r = await client.get(f"/sessions/{sid}")
    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "state": "active", "conversation_id": None, "resumed": False,
                        "turns": 1, "expires_in_seconds": 1700,
                        "messages": [{"role": "user", "content": "remember the heron", "redacted": False},
                                     {"role": "assistant", "content": "Hello from qwen",
                                      "redacted": False}]}
    # A GET is not activity: the countdown keeps running.
    clock.advance(100)
    assert (await client.get(f"/sessions/{sid}")).json()["expires_in_seconds"] == 1600
    assert await db_rows(client) == {"conversations": [], "messages": [], "memories": []}


# ------------------------------------------------------------------ /end
async def test_end_asks_the_question(client):
    sid = await new_session(client)
    await say(client, sid)
    body = await end(client, sid)
    assert body == {"session_id": sid, "state": "ended", "turns": 1, "question": SAVE_QUESTION,
                    "default": "no"}
    assert await end(client, sid) == body                      # idempotent
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "ended"


async def test_end_with_zero_turns_discards(client):
    sid = await new_session(client)
    body = await end(client, sid)
    assert body == {"session_id": sid, "state": "discarded", "turns": 0, "question": None,
                    "default": "no"}
    err(await client.get(f"/sessions/{sid}"), "session_not_found")


@pytest.mark.parametrize("kwargs", [
    {"content": b"save=1", "headers": {"content-type": "application/x-www-form-urlencoded"}},
    {"content": b"{}", "headers": {"content-type": "text/plain"}},
    {"content": b"", "headers": {"content-type": "text/plain"}},
    {"json": {"save": True}},
    {"json": []},
    {"content": b"{", "headers": {"content-type": "application/json"}},
])
async def test_end_refuses_bodies(client, kwargs):
    sid = await new_session(client)
    await say(client, sid)
    r = await client.post(f"/sessions/{sid}/end", **kwargs)
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "active"


async def test_end_accepts_empty_json_object(client):
    sid = await new_session(client)
    await say(client, sid)
    r = await client.post(f"/sessions/{sid}/end", json={})
    assert r.status_code == 200 and r.json()["state"] == "ended"


async def test_end_unknown_session(client):
    err(await client.post(f"/sessions/{'1' * 32}/end"), "session_not_found")


# ------------------------------------------------------------------ /decision
@pytest.mark.parametrize("payload", [
    {}, {"save": "yes"}, {"save": "true"}, {"save": 1}, {"save": 0}, {"save": None}, {"save": []},
    {"save": "no"}, {"save": True, "extra": 1}, {"Save": True}, [True], "true",
])
async def test_decision_requires_a_strict_boolean(client, payload):
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    r = await client.post(f"/sessions/{sid}/decision", json=payload)
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "ended"   # still ended
    assert await db_rows(client) == {"conversations": [], "messages": [], "memories": []}


async def test_decision_missing_body_and_form(client):
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    assert (await client.post(f"/sessions/{sid}/decision")).status_code == 422
    assert (await client.post(f"/sessions/{sid}/decision", data={"save": "true"})).status_code == 422
    assert (await client.post(f"/sessions/{sid}/decision", content=b'{"save": true}',
                              headers={"content-type": "text/plain"})).status_code == 422
    assert await db_rows(client) == {"conversations": [], "messages": [], "memories": []}


async def test_decision_no_discards(client):
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    r = await decide(client, sid, False)
    assert r.status_code == 200 and r.json() == {"saved": False, "discarded": True}
    err(await client.get(f"/sessions/{sid}"), "session_not_found")
    err(await decide(client, sid, True), "session_not_found")        # repeat decision → 404
    assert await db_rows(client) == {"conversations": [], "messages": [], "memories": []}


async def test_decision_yes_saves_once(client):
    sid = await new_session(client)
    await say(client, sid, "first question")
    await say(client, sid, "second question")
    await end(client, sid)
    r = await decide(client, sid, True)
    assert r.status_code == 200
    body = r.json()
    assert body["saved"] is True and body["created"] is True and body["message_count"] == 4
    assert HEX32.match(body["conversation_id"])
    err(await decide(client, sid, True), "session_not_found")        # repeat decision → 404
    err(await decide(client, sid, False), "session_not_found")
    rows = await db_rows(client)
    assert len(rows["conversations"]) == 1 and len(rows["messages"]) == 4


async def test_decision_before_end_is_409(client):
    sid = await new_session(client)
    await say(client, sid)
    err(await decide(client, sid, True), "session_not_ended")
    err(await decide(client, sid, False), "session_not_ended")
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "active"
    assert await db_rows(client) == {"conversations": [], "messages": [], "memories": []}


# ------------------------------------------------------------------ idle expiry
async def test_idle_session_expires_and_is_discarded(make_client):
    async with make_client(session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        sid = await new_session(c)
        await say(c, sid)
        clock.advance(59)
        assert (await c.get(f"/sessions/{sid}")).json()["expires_in_seconds"] == 1
        clock.advance(1)
        err(await c.get(f"/sessions/{sid}"), "session_not_found")
        assert len(c.app.state.sessions) == 0
        assert await db_rows(c) == {"conversations": [], "messages": [], "memories": []}


async def test_activity_extends_the_idle_window(make_client):
    async with make_client(session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        sid = await new_session(c)
        for _ in range(3):
            clock.advance(50)
            await say(c, sid)
        clock.advance(50)
        assert (await c.get(f"/sessions/{sid}")).status_code == 200


async def test_ended_sessions_expire_too(make_client):
    async with make_client(session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        sid = await new_session(c)
        await say(c, sid)
        await end(c, sid)
        clock.advance(61)
        err(await decide(c, sid, True), "session_not_found")
        assert await db_rows(c) == {"conversations": [], "messages": [], "memories": []}


async def test_sweep_releases_the_conversation_lock(make_client):
    async with make_client(session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        cid = await saved_conversation(c, "hello")
        await new_session(c, cid)
        assert c.app.state.gate.held(cid) == "session"
        clock.advance(61)
        assert c.app.state.sessions.sweep() == 1
        assert c.app.state.gate.held(cid) is None


async def test_busy_session_is_not_expired(make_client):
    async with make_client(session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        sid = await new_session(c)
        assert c.app.state.session_locks.try_acquire(sid, "turn")
        clock.advance(120)
        assert c.app.state.sessions.sweep() == 0
        c.app.state.session_locks.release(sid, "turn")
        assert c.app.state.sessions.sweep() == 1


# ------------------------------------------------------------------ resume
async def test_resume_reports_saved_turns_and_sends_history(client, fake_ollama):
    cid = await saved_conversation(client, "my code word is heron")
    r = await client.post("/sessions", json={"conversation_id": cid})
    assert r.status_code == 201
    body = r.json()
    assert body["resumed"] is True and body["conversation_id"] == cid and body["turns"] == 1
    sid = body["session_id"]
    reply = await say(client, sid, "what was my code word?")
    assert reply["turn"] == 2 and reply["context"]["history_messages"] == 2
    msgs = fake_ollama.calls[-1]["messages"]
    assert msgs[1]["content"] == "my code word is heron"


async def test_conversation_open_in_one_session_only(client):
    cid = await saved_conversation(client)
    await new_session(client, cid)
    err(await client.post("/sessions", json={"conversation_id": cid}), "conversation_busy")
    assert (await client.post("/sessions", json={"conversation_id": cid})).headers["retry-after"] == "5"


async def test_resume_lock_released_after_decision_and_discard(client):
    cid = await saved_conversation(client)
    sid = await new_session(client, cid)
    assert (await end(client, sid))["state"] == "discarded"          # no new turns
    assert client.app.state.gate.held(cid) is None
    sid = await new_session(client, cid)
    await say(client, sid)
    await end(client, sid)
    await decide(client, sid, False)
    assert client.app.state.gate.held(cid) is None


async def test_resumed_save_appends(client):
    cid = await saved_conversation(client, "one")
    sid = await new_session(client, cid)
    await say(client, sid, "two")
    await end(client, sid)
    r = await decide(client, sid, True)
    assert r.json() == {"saved": True, "conversation_id": cid, "message_count": 4, "created": False}
    rows = await db_rows(client)
    assert len(rows["conversations"]) == 1
    assert [m[3] for m in rows["messages"]] == ["one", "Hello from qwen", "two", "Hello from qwen"]


async def test_shutdown_discards_every_session(make_client):
    async with make_client() as c:
        sid = await new_session(c)
        await say(c, sid)
        sessions = c.app.state.sessions
    assert len(sessions) == 0
