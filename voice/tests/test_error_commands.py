"""Run 9 V5: "stop listening", "stop" and "goodbye" are heard during the error hold too (directive §7: an explicit way to
stop listening at all times). Before, nothing spoken was heard for the 3 seconds after an error. Everything else that is
said in that time is still ignored, exactly as before."""
from __future__ import annotations

import asyncio
import threading

import pytest

from daemon_fakes import silence, speech, wake_frames
from test_daemon import QUESTION, Rig
from test_live_loop import anyio_backend, key, live, no_audio_library_loaded, say, until  # noqa: F401
from voice.backend_client import BackendError
from voice.commands import classify
from voice.daemon import SPOKEN
from voice.state import ERROR_SPEECH_GRACE_S, Action, State, VoiceStateMachine

pytestmark = pytest.mark.anyio


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sm(clock):
    m = VoiceStateMachine(clock=clock)
    m.enable("ui")
    m.error("busy")
    return m


# ------------------------------------------------------------------ state machine
def test_speech_in_the_error_hold_does_not_leave_it(sm):
    assert sm.speech_start() == [] and sm.state == State.ERROR


def test_the_hold_waits_for_speech_that_has_begun_but_only_for_a_bounded_time(sm, clock):
    clock.t += 2.9
    sm.speech_start()
    clock.t += 1.0                                             # 3.9 s: past the normal hold, still listening
    assert sm.tick() == [] and sm.state == State.ERROR
    for _ in range(20):                                        # more speech never extends it again
        sm.speech_start()
        clock.t += 0.1
        sm.tick()
    assert sm.state == State.ERROR
    clock.t = 100.0 + 3.0 + ERROR_SPEECH_GRACE_S
    assert Action.CLEAR_BUFFERS in sm.tick() and sm.state == State.STANDBY


def test_the_hold_is_the_normal_one_without_speech_and_after_finished_speech(sm, clock):
    clock.t += 2.99
    assert sm.tick() == [] and sm.state == State.ERROR
    sm.speech_start()
    sm.error_speech_done()
    clock.t += 0.02
    sm.tick()
    assert sm.state == State.STANDBY


def test_the_extension_does_not_survive_into_the_next_error(sm, clock):
    sm.speech_start()
    sm.error("busy")
    clock.t += 3.0
    sm.tick()
    assert sm.state == State.STANDBY


@pytest.mark.parametrize("source", ["ui", "hotkey", "voice"])
def test_stop_speaking_silences_the_error_notice(sm, source):
    assert sm.barge_in(source) == [Action.FLUSH_OUTPUT, Action.CANCEL_TURN] and sm.state == State.STANDBY


def test_a_wake_word_still_does_nothing_in_the_error_hold(sm):
    assert sm.wake(1.0) == [] and sm.barge_in("wake") == [] and sm.state == State.ERROR and not sm.wake_active


# ------------------------------------------------------------------ daemon
async def in_error(**cfg):
    r = Rig(**cfg)
    await r.enable()
    r.client.fail_next_chat(500, "internal_error")
    await r.say("tell me about two plus two")
    await r.settle()
    assert r.state == State.ERROR and r.spoken() == [SPOKEN["error"]]
    return r


@pytest.mark.parametrize("echo_mode", ["headphones", "half_duplex"])
@pytest.mark.parametrize("words", ["stop listening", "Hey JARVIS, stop listening.", "mute"])
async def test_spoken_stop_listening_works_in_the_error_state(words, echo_mode):
    r = await in_error(echo_mode=echo_mode)
    await r.say(words, wake=False)
    assert r.state == State.MUTED and r.d.input_open is False and r.inputs == [True, False]
    assert len(r.d.utt) == 0 and len(r.d.preroll) == 0                  # no audio kept
    await r.feed(wake_frames() + speech(1.0) + silence(1.0))
    assert r.state == State.MUTED                                       # and never resumes by voice


async def test_stop_listening_that_begins_at_the_end_of_the_hold_is_still_heard():
    r = await in_error()
    await r.feed(silence(1.0))
    while r.clock.t < r.d.sm.entered_at + 2.7:
        await r.feed(silence(0.08))
    assert r.state == State.ERROR
    await r.say("stop listening", wake=False)
    assert r.state == State.MUTED


async def test_spoken_stop_silences_the_notice_and_goes_to_standby():
    r = await in_error()
    flushes = len(r.client.names())
    await r.say("stop", wake=False)
    assert r.state == State.STANDBY and r.d.sm.history[-1].reason == "barge_in:voice"
    assert r.client.names()[flushes:] == []                             # no turn was running: nothing to cancel


async def test_stop_also_prevents_a_notice_that_is_still_being_synthesised():
    r = Rig()
    await r.enable()
    release, real, began = threading.Event(), r.tts.synth, threading.Event()

    def slow(sentence):
        began.set()
        release.wait(5)
        return real(sentence)
    r.tts.synth = slow
    r.client.fail_next_chat(500, "internal_error")
    await r.say("tell me about two plus two")
    while not began.is_set():
        await asyncio.sleep(0.01)
    assert r.state == State.ERROR
    await r.d.control("stop_speaking", "hotkey")
    release.set()
    await r.settle()
    await asyncio.sleep(0.05)
    assert r.state == State.STANDBY and r.sink.chunks == []


@pytest.mark.parametrize("by", ["voice", "hotkey", "ui"])
async def test_goodbye_in_the_error_state_asks_the_save_question(by):
    r = Rig()
    await r.enable()
    await r.say("tell me about two plus two")
    await r.settle()
    r.client.fail_next_chat(500, "internal_error")
    await r.say("and three", wake=False)
    await r.settle()
    assert r.state == State.ERROR
    if by == "voice":
        await r.say("goodbye", wake=False)
    else:
        await r.d.control("end_conversation", by)
    await r.settle()
    assert r.state == State.AWAITING_CONFIRMATION and r.spoken()[-1] == QUESTION
    await r.feed(silence(10.5))
    assert r.client.decisions() == [False] and r.state == State.STANDBY   # silence is still a No


@pytest.mark.parametrize("by", ["hotkey", "ui"])
async def test_goodbye_by_key_or_page_also_stops_a_notice_that_is_still_being_synthesised(by):
    r = Rig()
    await r.enable()
    await r.say("tell me about two plus two")
    await r.settle()
    release, real, began = threading.Event(), r.tts.synth, threading.Event()

    def slow(sentence):
        if sentence == SPOKEN["error"]:
            began.set()
            release.wait(5)
        return real(sentence)
    r.tts.synth = slow
    r.client.fail_next_chat(500, "internal_error")
    await r.say("and three", wake=False)
    while not began.is_set():
        await asyncio.sleep(0.01)
    r.sink.clear()
    await r.d.control("end_conversation", by)
    await r.settle()
    release.set()
    await asyncio.sleep(0.05)
    assert r.state == State.AWAITING_CONFIRMATION and len(r.sink.chunks) == 1      # the question, not the notice


async def test_goodbye_without_a_conversation_goes_to_standby():
    r = Rig()
    await r.enable()
    r.client.errors["create_session"] = BackendError(0, "backend_unreachable")
    await r.say("tell me about two plus two")
    await r.settle()
    assert r.state == State.ERROR
    await r.say("goodbye", wake=False)
    await r.settle()
    assert r.state == State.STANDBY and "decide" not in r.client.names()


@pytest.mark.parametrize("words", ["what is the time", "yes", "save it", "resume", "start listening", "open safari",
                                   "remember that I like tea", "please stop listening to the radio", "", "stop the music"])
async def test_anything_else_said_in_the_error_state_is_ignored(words):
    r = await in_error()
    calls, agent, spoken = r.client.names(), list(r.client.agent_calls), r.spoken()
    await r.say(words, wake=False)
    assert r.client.names() == calls and r.client.agent_calls == agent and r.spoken() == spoken
    assert r.d.counters["not_caught"] == 0 and r.state in (State.ERROR, State.STANDBY)
    await r.feed(silence(4.0))
    assert r.state == State.STANDBY


async def test_an_unclear_or_failed_recognition_in_the_error_state_does_nothing():
    r = await in_error()
    await r.say("stop listening", conf=0.1, wake=False)                 # below the confidence limit, as everywhere
    assert r.state == State.ERROR
    r = await in_error()

    def boom(pcm):
        raise RuntimeError("x")
    r.stt.transcribe = boom
    await r.feed(speech(0.5) + silence(1.0))
    assert r.state == State.ERROR
    await r.feed(silence(6.0))
    assert r.state == State.STANDBY


async def test_long_noise_in_the_error_state_ends_in_a_clean_standby():
    r = await in_error()
    await r.feed(speech(8.0))
    assert r.state == State.STANDBY and r.stt.calls == 1                # only the first question was transcribed
    assert len(r.d.utt) == 0 and r.d._capturing is False
    r.client.reply("Fine.")
    await r.say("tell me about two plus two")
    await r.settle()
    assert r.spoken()[-1] == "Fine."


async def test_stop_listening_wins_even_if_the_hold_ends_while_it_is_recognised():
    r = await in_error()
    real = r.stt.transcribe

    def slow(pcm):
        r.d.sm._go(State.STANDBY, "error_done")                          # the hold ended meanwhile
        return real(pcm)
    r.stt.transcribe = slow
    await r.say("stop listening", wake=False)
    assert r.state == State.MUTED


def test_no_notice_is_itself_a_command():
    """On speakers the microphone can hear the notice itself."""
    assert [k for k, v in SPOKEN.items() if classify(v) is not None] == []


# ------------------------------------------------------------------ the whole live loop (fake devices, real backend)
async def test_live_loop_spoken_stop_after_an_error_closes_the_microphone(tmp_path):
    async with live(tmp_path) as rig:
        task = asyncio.ensure_future(rig.session.run(rig.keys))
        await until(lambda: rig.session.ready is not None and rig.session.ready.is_set())
        await key(rig, "r")
        rig.ollama.replies = [[""]]                                      # an empty answer: the turn fails
        await key(rig, "")
        await say(rig, "tell me about two plus two")
        await until(lambda: rig.d.sm.state == State.ERROR)
        await say(rig, "stop listening")
        await until(lambda: rig.d.sm.state == State.MUTED)
        assert not rig.mic.is_open and rig.mic_op.stream.closed and rig.d.sm.history[-1].reason == "stop:voice"
        await key(rig, "q")
        await asyncio.wait_for(task, 5)
        assert rig.session.shut_down and no_audio_library_loaded()
