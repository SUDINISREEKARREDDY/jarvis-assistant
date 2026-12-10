"""Run 4 M2 (E3): POST /sessions/{id}/cancel — idle, mid-stream, twice, wrong session, non-streaming turns,
origin guard, and that a later turn and a save work normally."""
from __future__ import annotations

import asyncio

import pytest

from p1_support import Gate, decide, end, new_session, say
from stream_support import StreamGate, parse_sse, stream_reply, stream_turn, wait_idle

pytestmark = pytest.mark.anyio


async def cancel(client, sid, **kw):
    return await client.post(f"/sessions/{sid}/cancel", **kw)


async def view(client, sid):
    return (await client.get(f"/sessions/{sid}")).json()


async def start_streaming(client, fake_ollama, sid, gate=None):
    gate = gate or StreamGate(first=("Spoken part. ",), rest=("Never spoken.",))
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    task = asyncio.create_task(client.post("/chat/stream", json={"message": "long question", "session_id": sid}))
    await gate.mid.wait()
    return gate, task


async def test_cancel_when_idle_is_a_no_op(client):
    sid = await new_session(client)
    for _ in range(2):
        r = await cancel(client, sid)
        assert r.status_code == 200 and r.json() == {"session_id": sid, "cancelled": False, "turns": 0}


async def test_cancel_mid_stream(client, fake_ollama, jarvis_logs):
    sid = await new_session(client)
    gate, task = await start_streaming(client, fake_ollama, sid)
    r = await cancel(client, sid)
    assert r.status_code == 200 and r.json() == {"session_id": sid, "cancelled": True, "turns": 0}
    # released before the cancel response returned
    assert client.app.state.session_locks.held(sid) is None
    assert client.app.state.chat_slots._value == 2
    assert gate.closed and not gate.finished                     # the Ollama stream was closed
    resp = await task
    events = parse_sse(resp.text)
    assert [e for e, _ in events] == ["start", "cancelled"]  # Run 6 (E6): text with no </think> is held back until a normal end; dropped on error/cancel
    assert events[-1][1] == {"session_id": sid, "turn": 0}
    assert (await view(client, sid))["turns"] == 0 and (await view(client, sid))["messages"] == []
    assert "stream turn cancelled" in jarvis_logs.text and sid not in jarvis_logs.text
    # idempotent afterwards
    r2 = await cancel(client, sid)
    assert r2.json()["cancelled"] is False


async def test_later_turn_and_save_work_after_cancel(client, fake_ollama):
    sid = await new_session(client)
    _, task = await start_streaming(client, fake_ollama, sid)
    await cancel(client, sid)
    await task
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("After the cancel.")
    _, events = await stream_turn(client, sid, "next question")
    assert events[-1][0] == "done" and events[-1][1]["turn"] == 1
    await end(client, sid)
    r = await decide(client, sid, True)
    assert r.status_code == 200 and r.json()["message_count"] == 2
    msgs = (await client.get(f"/conversations/{r.json()['conversation_id']}/messages")).json()["items"]
    assert [m["content"] for m in msgs] == ["next question", "After the cancel."]     # cancelled turn absent


async def test_cancel_twice_concurrently(client, fake_ollama):
    sid = await new_session(client)
    _, task = await start_streaming(client, fake_ollama, sid)
    r1, r2 = await asyncio.gather(cancel(client, sid), cancel(client, sid))
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["cancelled"] is True
    await task
    assert (await view(client, sid))["turns"] == 0
    assert client.app.state.session_locks.held(sid) is None


async def test_cancel_wrong_or_unknown_session(client, fake_ollama):
    s1, s2 = await new_session(client), await new_session(client)
    gate, task = await start_streaming(client, fake_ollama, s1)
    r = await cancel(client, s2)                                  # another session: nothing to cancel
    assert r.json()["cancelled"] is False
    assert client.app.state.session_locks.held(s1) == "turn"     # s1's turn untouched
    r = await cancel(client, "f" * 32)
    assert r.status_code == 404 and r.json()["code"] == "session_not_found"
    r = await cancel(client, "not-an-id")
    assert r.status_code == 422
    gate.release.set()
    events = parse_sse((await task).text)
    assert events[-1][0] == "done" and (await view(client, s1))["turns"] == 1


async def test_non_streaming_turn_is_not_cancellable(client, fake_ollama):
    gate = Gate("plain reply")
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    task = asyncio.create_task(client.post("/chat", json={"message": "q", "session_id": sid}))
    await gate.entered.wait()
    r = await cancel(client, sid)
    assert r.status_code == 409 and r.json()["code"] == "session_busy"
    gate.release.set()
    resp = await task
    assert resp.status_code == 200 and resp.json()["response"] == "plain reply"
    assert (await view(client, sid))["turns"] == 1


async def test_cancel_on_ended_session_and_after_decision(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = "x"
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    assert (await cancel(client, sid)).json()["cancelled"] is False
    await decide(client, sid, False)
    r = await cancel(client, sid)
    assert r.status_code == 404


@pytest.mark.parametrize("kw,status", [
    (dict(json={"x": 1}), 422), (dict(content=b"x", headers={"content-type": "text/plain"}), 422),
    (dict(json={}), 200), (dict(), 200),
])
async def test_cancel_body_rules(client, kw, status):
    sid = await new_session(client)
    assert (await cancel(client, sid, **kw)).status_code == status


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                                     {"Origin": "null"}])
async def test_cancel_is_origin_guarded(client, fake_ollama, headers):
    sid = await new_session(client)
    gate, task = await start_streaming(client, fake_ollama, sid)
    r = await cancel(client, sid, headers=headers)
    assert r.status_code == 403 and r.json()["code"] == "forbidden_origin"
    assert client.app.state.session_locks.held(sid) == "turn"     # not cancelled
    gate.release.set()
    assert parse_sse((await task).text)[-1][0] == "done"


async def test_cancel_after_client_disconnect(client, fake_ollama):
    """The client left (turn keeps running); a cancel still stops it and nothing is kept."""
    sid = await new_session(client)
    gate, task = await start_streaming(client, fake_ollama, sid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    r = await cancel(client, sid)
    assert r.json()["cancelled"] is True
    await wait_idle(client)
    assert (await view(client, sid))["turns"] == 0 and gate.closed and not gate.finished


async def test_cancel_during_fallback_before_text(client, fake_ollama):
    """Cancel while the turn is still waiting for the first token (no delta yet)."""
    gate = Gate("never")
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    task = asyncio.create_task(client.post("/chat/stream", json={"message": "q", "session_id": sid}))
    await gate.entered.wait()
    r = await cancel(client, sid)
    assert r.json()["cancelled"] is True
    events = parse_sse((await task).text)
    assert [e for e, _ in events] == ["start", "cancelled"]
    assert fake_ollama.models_called == ["qwen3:4b"]                # no fallback after a cancel
    assert client.app.state.chat_slots._value == 2


async def test_turn_cancelled_by_shutdown_ends_the_stream(client, fake_ollama):
    """A cancel that did not come from /cancel (server shutdown) still ends the SSE stream with an error event."""
    from backend.chat_service import _stream_turns
    sid = await new_session(client)
    gate, task = await start_streaming(client, fake_ollama, sid)
    handle = _stream_turns(client.app.state)[sid]
    handle.task.cancel()
    events = parse_sse((await asyncio.wait_for(task, 5)).text)
    assert [e for e, _ in events] == ["start", "error"] and events[-1][1]["code"] == "internal_error"  # Run 6 (E6): text with no </think> is held back until a normal end; dropped on error/cancel
    await wait_idle(client)
    assert (await view(client, sid))["turns"] == 0
    assert client.app.state.session_locks.held(sid) is None and client.app.state.chat_slots._value == 2
