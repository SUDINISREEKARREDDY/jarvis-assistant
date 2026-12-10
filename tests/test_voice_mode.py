"""Run 7 (T1): the optional ``"mode": "voice"`` on ``POST /sessions``.

* Absent (or null): every Ollama request is byte-identical to the default, and the session view is unchanged.
* ``"voice"``: VOICE_STYLE is appended to the system prompt of every turn (``/chat`` and ``/chat/stream``),
  after the memory block; nothing else in the request changes.
* The style line never reaches the transcript, the session view or a saved conversation.
* Validated as an enum: anything but "voice" or null is 422 ``invalid_request``.
"""
from __future__ import annotations

import json

import pytest

from backend.context import VOICE_STYLE, build_system, fixed_estimate, plan_first
from backend.ollama_service import SYSTEM_PROMPT
from p1_support import decide, end, new_session, say
from stream_support import stream_reply, stream_turn

pytestmark = pytest.mark.anyio


async def _session(client, body):
    r = await client.post("/sessions", json=body)
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


def _system(call) -> str:
    assert call["messages"][0]["role"] == "system"
    return call["messages"][0]["content"]


async def test_default_request_is_byte_identical_with_and_without_null_mode(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    for body in ({}, {"mode": None}, {"conversation_id": None}):
        sid = await _session(client, body)
        await say(client, sid, "how are you?")
    a, b, c = fake_ollama.calls[-3:]
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True) == json.dumps(c, sort_keys=True)
    assert _system(a) == SYSTEM_PROMPT
    assert VOICE_STYLE.strip() not in json.dumps(a)


async def test_voice_mode_appends_style_on_chat_and_stream(client, fake_ollama):
    sid = await _session(client, {"mode": "voice"})
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    await say(client, sid, "how are you?")
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Still fine.")
    r, events = await stream_turn(client, sid, "and now?")
    assert r.status_code == 200 and events[-1][0] == "done"
    plain, streamed = fake_ollama.calls[-2:]
    for call in (plain, streamed):
        assert _system(call) == SYSTEM_PROMPT + VOICE_STYLE
    # nothing else differs from a default session's request
    sid2 = await new_session(client)
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    await say(client, sid2, "how are you?")
    default = fake_ollama.calls[-1]
    v = dict(plain, messages=[dict(plain["messages"][0], content=SYSTEM_PROMPT)] + plain["messages"][1:])
    assert json.dumps(v, sort_keys=True) == json.dumps(default, sort_keys=True)


async def test_style_never_enters_transcript_view_or_saved_conversation(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Canberra."
    sid = await _session(client, {"mode": "voice"})
    plain_sid = await new_session(client)
    await say(client, sid, "capital of Australia?")
    view = (await client.get(f"/sessions/{sid}")).json()
    plain_view = (await client.get(f"/sessions/{plain_sid}")).json()
    assert set(view) == set(plain_view)                       # no new field in the session view
    assert [m["content"] for m in view["messages"]] == ["capital of Australia?", "Canberra."]
    await end(client, sid)
    r = await decide(client, sid, True)
    assert r.status_code == 200 and r.json()["saved"] is True
    cid = r.json()["conversation_id"]
    msgs = (await client.get(f"/conversations/{cid}/messages")).json()
    text = json.dumps(msgs)
    assert "capital of Australia?" in text and "Canberra." in text
    assert "spoken aloud" not in text and "markdown" not in text


async def test_history_of_a_voice_session_is_not_styled(client, fake_ollama):
    """Only the system prompt carries the style; earlier turns are sent as they were said and answered."""
    sid = await _session(client, {"mode": "voice"})
    fake_ollama.chat_behaviour["qwen3:4b"] = "First."
    await say(client, sid, "one")
    fake_ollama.chat_behaviour["qwen3:4b"] = "Second."
    await say(client, sid, "two")
    msgs = fake_ollama.calls[-1]["messages"]
    assert [m["content"] for m in msgs[1:]] == ["one", "First.", "two"]
    assert sum(VOICE_STYLE in m["content"] for m in msgs) == 1


async def test_resumed_conversation_in_voice_mode(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Saved answer."
    first = await new_session(client)
    await say(client, first, "remember this chat")
    await end(client, first)
    cid = (await decide(client, first, True)).json()["conversation_id"]
    sid = await _session(client, {"conversation_id": cid, "mode": "voice"})
    fake_ollama.chat_behaviour["qwen3:4b"] = "Resumed."
    await say(client, sid, "continue")
    call = fake_ollama.calls[-1]
    assert _system(call) == SYSTEM_PROMPT + VOICE_STYLE
    assert [m["content"] for m in call["messages"][1:]] == ["remember this chat", "Saved answer.", "continue"]


@pytest.mark.parametrize("mode", ["loud", "VOICE", "Voice", "", " voice", 1, True, ["voice"], {"v": 1}])
async def test_mode_is_an_enum(client, mode):
    r = await client.post("/sessions", json={"mode": mode})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "invalid_request" and set(body) >= {"detail", "code", "request_id"}


async def test_unknown_fields_are_still_refused(client):
    r = await client.post("/sessions", json={"mode": "voice", "style": "short"})
    assert r.status_code == 422 and r.json()["code"] == "invalid_request"


def test_plan_first_default_is_unchanged_and_voice_counts_in_the_budget():
    base = plan_first(["likes tea"], [], "hi")
    assert base == plan_first(["likes tea"], [], "hi", voice=False)
    assert base.system == build_system(["likes tea"], ())
    voice = plan_first(["likes tea"], [], "hi", voice=True)
    assert voice.system == base.system + VOICE_STYLE           # after the memory block
    assert voice.fixed_est == fixed_estimate(voice.system, "hi") > base.fixed_est


def test_voice_style_text():
    s = VOICE_STYLE
    assert s.startswith("\n\n") and "one to three" in s and "markdown" in s
    assert len(s) < 300                                        # a small, fixed addition
