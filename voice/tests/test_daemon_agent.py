"""Run 5 R2: the daemon asks /voice/agent before streaming a chat turn (fake backend, fake engines, no models)."""
from __future__ import annotations

import pytest

from voice.backend_client import BackendError
from voice.commands import REMEMBER_REPLY
from voice.daemon import AGENT_CONFIRM_REFUSED
from voice.state import State

from test_daemon import Rig

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def turn(text, *agent_replies, rig=None):
    r = rig or Rig()
    if rig is None:
        await r.enable()
    r.client.agent_replies.extend(agent_replies)
    await r.say(text)
    await r.settle()
    return r


async def test_tool_result_is_spoken_and_opens_no_conversation():
    r = await turn("what time is it", {"kind": "tool", "speech": "It's 10:15 AM.", "code": "ok"})
    assert r.client.agent_calls == ["what time is it"]
    assert r.spoken() == ["It's 10:15 AM."] and r.client.calls == [] and r.client.sessions == 0
    assert r.d.counters["tools"] == 1 and r.state == State.FOLLOW_UP


async def test_tool_refusal_is_spoken_generically():
    r = await turn("open terminal", {"kind": "tool", "speech": "Sorry, I can't do that.", "code": "invalid_arguments"})
    assert r.spoken() == ["Sorry, I can't do that."] and r.client.calls == []


async def test_chat_falls_through_to_a_streamed_turn():
    r = Rig()
    await r.enable()
    r.client.reply("Canberra.")
    await turn("what is the capital of Australia", {"kind": "chat"}, rig=r)
    assert r.client.agent_calls == ["what is the capital of Australia"]
    assert [c[0] for c in r.client.calls] == ["create_session", "chat"] and r.spoken() == ["Canberra."]


@pytest.mark.parametrize("err", [BackendError(503, "agent_unavailable"), BackendError(0, "backend_unreachable"),
                                 BackendError(200, "bad_response"), BackendError(0, "no_token")])
async def test_agent_errors_fall_back_to_chat(err):
    r = Rig()
    await r.enable()
    r.client.reply("Hello there.")
    await turn("hello", err, rig=r)
    assert [c[0] for c in r.client.calls] == ["create_session", "chat"] and r.spoken() == ["Hello there."]


async def test_local_control_words_win_without_asking_the_agent():
    r = Rig()
    await r.enable()
    await r.say("Hey JARVIS, stop listening")
    await r.settle()
    assert r.client.agent_calls == [] and r.state == State.MUTED
    r = await turn("remember that my code is 4412")
    assert r.client.agent_calls == [] and r.spoken() == [REMEMBER_REPLY]


async def test_backend_control_replies_are_obeyed_and_unknown_ones_refused():
    r = await turn("please hush", {"kind": "control", "name": "stop_listening"})
    assert r.state == State.MUTED and r.d.input_open is False and r.client.calls == []
    r = await turn("whatever", {"kind": "control", "name": "format_disk"})
    assert r.spoken() == [REMEMBER_REPLY] and r.client.calls == []


async def test_confirmation_requests_are_refused_by_voice():
    r = await turn("make a note", {"kind": "confirm", "prompt": "Should I create a note?"})
    assert r.spoken() == [AGENT_CONFIRM_REFUSED] and r.client.calls == []


async def test_tool_speech_never_says_the_wake_name():
    r = await turn("status", {"kind": "tool", "speech": "JARVIS is online.", "code": "ok"})
    assert all("jarvis" not in s.lower() for s in r.spoken())
