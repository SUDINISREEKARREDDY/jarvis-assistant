"""Run 4 M2 (E1): POST /chat/stream — event order, same checks and error shapes as /chat, partial failure,
client disconnect, concurrency with the turn lock and chat slots, redaction, limits and the origin guard."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from p1_support import Gate, decide, end, new_session, say
from stream_support import StreamGate, delta_line, line, parse_sse, raw_stream, stream_reply, stream_turn, wait_idle

pytestmark = pytest.mark.anyio
ORIGIN = "http://127.0.0.1:8001"


async def view(client, sid):
    return (await client.get(f"/sessions/{sid}")).json()


async def test_event_order_and_done_body(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Two plus ", "two is four.")
    sid = await new_session(client)
    r, events = await stream_turn(client, sid, "what is two plus two?")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-store" and len(r.headers["x-request-id"]) == 16
    kinds = [e for e, _ in events]
    assert kinds == ["start", "delta", "delta", "done"]
    assert events[0][1] == {"session_id": sid, "turn": 1}
    assert "".join(d["text"] for e, d in events if e == "delta") == "Two plus two is four."
    done = events[-1][1]
    assert set(done) == {"assistant", "response", "model", "session_id", "turn", "finish_reason", "redacted",
                         "context"}
    assert done["response"] == "Two plus two is four." and done["turn"] == 1 and done["model"] == "qwen3:4b"
    assert done["finish_reason"] == "stop" and done["redacted"] is False
    v = await view(client, sid)
    assert v["turns"] == 1 and [m["content"] for m in v["messages"]] == ["what is two plus two?",
                                                                       "Two plus two is four."]


async def test_done_body_matches_chat_with_session(client, fake_ollama):
    """The same turn through /chat and /chat/stream gives the same body (apart from the turn number)."""
    sid = await new_session(client)
    fake_ollama.chat_behaviour["qwen3:4b"] = "Same answer."
    plain = await say(client, sid, "q1")
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Same answer.")
    _, events = await stream_turn(client, sid, "q2")
    streamed = events[-1][1]
    assert set(streamed) == set(plain)
    assert streamed["turn"] == plain["turn"] + 1 == 2
    assert streamed["context"]["history_messages"] == 2


async def test_history_is_used_in_later_streamed_turns(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("First.")
    sid = await new_session(client)
    await stream_turn(client, sid, "one")
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Second.")
    await stream_turn(client, sid, "two")
    msgs = fake_ollama.calls[-1]["messages"]
    assert [m["content"] for m in msgs[1:]] == ["one", "First.", "two"]


async def test_session_id_is_required(client):
    r = await client.post("/chat/stream", json={"message": "hi"})
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"


@pytest.mark.parametrize("body", [{"message": "hi", "session_id": "nothex"}, {"message": "", "session_id": "a" * 32},
                                  {"message": "hi", "session_id": "a" * 32, "extra": 1},
                                  {"message": 5, "session_id": "a" * 32}])
async def test_invalid_bodies(client, body):
    r = await client.post("/chat/stream", json=body)
    assert r.status_code == 422 and set(r.json()) >= {"detail", "code", "request_id"}


async def test_unknown_session_404_json(client):
    r = await client.post("/chat/stream", json={"message": "hi", "session_id": "a" * 32})
    assert r.status_code == 404 and r.json()["code"] == "session_not_found"
    assert r.headers["content-type"].startswith("application/json")


async def test_message_too_long(make_client):
    async with make_client(max_message_chars=10, max_body_bytes=1024 * 13) as client:
        sid = await new_session(client)
        r = await client.post("/chat/stream", json={"message": "x" * 11, "session_id": sid})
        assert r.status_code == 422 and r.json()["code"] == "message_too_long"
        assert (await view(client, sid))["turns"] == 0


async def test_body_size_limit(client):
    sid = await new_session(client)
    r = await client.post("/chat/stream", content=b'{"message":"' + b"x" * 140_000 + b'","session_id":"'
                          + sid.encode() + b'"}', headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.json()["code"] == "payload_too_large"


async def test_ended_session_409(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("a")
    sid = await new_session(client)
    await stream_turn(client, sid)
    await end(client, sid)
    r, _ = await stream_turn(client, sid)
    assert r.status_code == 409 and r.json()["code"] == "session_ended"


@pytest.mark.parametrize("headers,ok", [
    ({"Origin": "https://evil.example"}, False), ({"Origin": "null"}, False),
    ({"Sec-Fetch-Site": "cross-site"}, False), ({"Sec-Fetch-Site": "same-site"}, False),
    ({"Origin": ORIGIN}, True), ({"Sec-Fetch-Site": "same-origin"}, True), ({}, True),
])
async def test_origin_guard(client, fake_ollama, headers, ok):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("fine")
    sid = await new_session(client)
    r = await client.post("/chat/stream", json={"message": "hi", "session_id": sid}, headers=headers)
    if ok:
        assert r.status_code == 200 and parse_sse(r.text)[-1][0] == "done"
    else:
        assert r.status_code == 403 and r.json()["code"] == "forbidden_origin"
        assert (await view(client, sid))["turns"] == 0 and fake_ollama.calls == []


async def test_get_is_not_allowed(client):
    r = await client.get("/chat/stream")
    assert r.status_code == 405


async def test_partial_failure_mid_stream(client, fake_ollama):
    """Text was streamed, then Ollama failed: error event, nothing added to the transcript, no fallback."""
    fake_ollama.chat_behaviour["qwen3:4b"] = raw_stream(delta_line("Half an ans") + line({"error": "crash /x"}))
    sid = await new_session(client)
    r, events = await stream_turn(client, sid)
    assert r.status_code == 200
    assert [e for e, _ in events] == ["start", "error"]  # Run 6 (E6): text with no </think> is held back until a normal end; dropped on error/cancel
    err = events[-1][1]
    assert err == {"detail": "The language model returned an error.", "code": "ollama_error",
                   "request_id": r.headers["x-request-id"], "status": 502}
    assert fake_ollama.models_called == ["qwen3:4b"]
    assert (await view(client, sid))["turns"] == 0
    assert client.app.state.session_locks.held(sid) is None and client.app.state.chat_slots._value == 2
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Works again.")
    _, events = await stream_turn(client, sid)
    assert events[-1][0] == "done" and (await view(client, sid))["turns"] == 1


async def test_failure_before_any_text_falls_back(client, fake_ollama):
    fake_ollama.chat_behaviour = {"qwen3:4b": 500, "llama3.2:3b": stream_reply("From llama.")}
    sid = await new_session(client)
    _, events = await stream_turn(client, sid)
    assert events[-1][0] == "done" and events[-1][1]["model"] == "llama3.2:3b"


async def test_unreachable_gives_error_event_503(client, fake_ollama):
    fake_ollama.chat_behaviour = {"qwen3:4b": httpx.ConnectError("down"), "llama3.2:3b": stream_reply("x")}
    sid = await new_session(client)
    _, events = await stream_turn(client, sid)
    assert [e for e, _ in events] == ["start", "error"]
    assert events[-1][1]["code"] == "ollama_unavailable" and events[-1][1]["status"] == 503
    assert (await view(client, sid))["turns"] == 0


async def test_overflow_without_history_gives_422_event(client, fake_ollama):
    from p1_support import overflow_response
    fake_ollama.chat_behaviour["qwen3:4b"] = lambda r: overflow_response(6011)
    sid = await new_session(client)
    _, events = await stream_turn(client, sid)
    assert events[-1][1]["code"] == "context_overflow" and events[-1][1]["status"] == 422
    assert fake_ollama.models_called == ["qwen3:4b"]


async def test_redaction_applies_before_the_transcript(client, fake_ollama):
    secret = "sk-ant-api03-" + "A" * 90
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Your key is ", secret, ".")
    sid = await new_session(client)
    _, events = await stream_turn(client, sid, f"my key is {secret}")
    done = events[-1][1]
    assert done["redacted"] is True and secret in done["response"]         # the reply itself, once
    v = await view(client, sid)
    assert all(secret not in m["content"] for m in v["messages"])
    assert all(m["redacted"] for m in v["messages"])


async def test_client_disconnect_does_not_interrupt_the_turn(client, fake_ollama, jarvis_logs):
    gate = StreamGate(first=("Late ",), rest=("answer.",))
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    req = asyncio.create_task(client.post("/chat/stream", json={"message": "q", "session_id": sid}))
    await gate.mid.wait()
    req.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req
    assert client.app.state.session_locks.held(sid) == "turn"
    gate.release.set()
    await wait_idle(client)
    v = await view(client, sid)
    assert v["turns"] == 1 and v["messages"][1]["content"] == "Late answer."
    assert client.app.state.session_locks.held(sid) is None and client.app.state.chat_slots._value == 2


async def test_turn_lock_shared_with_chat(client, fake_ollama):
    gate = StreamGate()
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    req = asyncio.create_task(stream_turn(client, sid))
    await gate.mid.wait()
    r = await client.post("/chat", json={"message": "x", "session_id": sid})
    assert r.status_code == 409 and r.json()["code"] == "session_busy" and r.headers["retry-after"] == "5"
    r2, _ = await stream_turn(client, sid)
    assert r2.status_code == 409 and r2.json()["code"] == "session_busy"
    r3 = await client.post(f"/sessions/{sid}/end")
    assert r3.status_code == 409 and r3.json()["code"] == "session_busy"
    gate.release.set()
    resp, events = await req
    assert events[-1][0] == "done"
    assert (await view(client, sid))["turns"] == 1


async def test_slots_shared_with_chat_and_busy_429(client, fake_ollama):
    g1, g2 = StreamGate(), Gate("plain")
    fake_ollama.chat_behaviour["qwen3:4b"] = g1
    s1, s2, s3 = await new_session(client), await new_session(client), await new_session(client)
    t1 = asyncio.create_task(stream_turn(client, s1))
    await g1.mid.wait()
    fake_ollama.chat_behaviour["qwen3:4b"] = g2
    t2 = asyncio.create_task(client.post("/chat", json={"message": "x", "session_id": s2}))
    await g2.entered.wait()
    r, _ = await stream_turn(client, s3)
    assert r.status_code == 429 and r.json()["code"] == "busy" and r.headers["retry-after"] == "5"
    assert client.app.state.session_locks.held(s3) is None                  # not left locked
    g1.release.set()
    g2.release.set()
    await t1
    assert (await t2).status_code == 200
    assert client.app.state.chat_slots._value == 2


async def test_logs_hold_no_text_or_session_id(client, fake_ollama, jarvis_logs):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("ZEBRA-REPLY-7781 here.")
    sid = await new_session(client)
    await stream_turn(client, sid, "PELICAN-PROMPT-4412")
    logs = jarvis_logs.text
    assert "chat stream ok" in logs
    for secret in ("ZEBRA-REPLY-7781", "PELICAN-PROMPT-4412", sid):
        assert secret not in logs


async def test_save_after_streamed_turns(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Streamed reply.")
    sid = await new_session(client)
    await stream_turn(client, sid, "streamed question")
    await end(client, sid)
    r = await decide(client, sid, True)
    assert r.status_code == 200 and r.json()["saved"] is True and r.json()["message_count"] == 2
    cid = r.json()["conversation_id"]
    msgs = (await client.get(f"/conversations/{cid}/messages")).json()["items"]
    assert [m["content"] for m in msgs] == ["streamed question", "Streamed reply."]
