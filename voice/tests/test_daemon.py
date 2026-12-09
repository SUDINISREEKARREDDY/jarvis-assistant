"""M3: the conversation loop with fake engines and a scripted backend client (no models, no network)."""
from __future__ import annotations

import asyncio
import logging

import pytest

from voice.audio_io import MemorySink
from voice.backend_client import BackendError
from voice.commands import REMEMBER_REPLY
from voice.config import load_config
from voice.daemon import SPOKEN, VoiceDaemon
from voice.state import State

from daemon_fakes import (FakeClient, FakeSTT, FakeTTS, FakeVAD, FakeWake, FrameClock, silence, speech,
                          wake_frames)

QUESTION = "Would you like to save this conversation?"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Rig:
    def __init__(self, *, echo_mode="headphones", wake_score=0.9, **cfg):
        self.cfg = load_config(env={}, echo_mode=echo_mode, **cfg)
        self.clock = FrameClock()
        self.client = FakeClient()
        self.stt = FakeSTT()
        self.tts = FakeTTS()
        self.sink = MemorySink()
        self.wake = FakeWake(wake_score)
        self.vad = FakeVAD()
        self.inputs = []
        self.d = VoiceDaemon(self.cfg, client=self.client, wake=self.wake, vad=self.vad, stt=self.stt,
                             tts=self.tts, sink=self.sink, clock=self.clock, on_input=self.inputs.append)

    @property
    def state(self):
        return self.d.sm.state

    async def enable(self):
        await self.d.control("resume", "ui")

    async def feed(self, frames):
        for f in frames:
            self.clock.t += 0.08
            await self.d.process_frame(f)
            await asyncio.sleep(0)

    async def settle(self):
        await self.d.wait_turn()
        for _ in range(5):
            await asyncio.sleep(0)

    async def say(self, text, conf=0.99, seconds=1.0, wake=True):
        """Wake (optional), speak, then 1 s of silence → endpoint → transcript ``text``."""
        self.stt.push(text, conf)
        if wake:
            await self.feed(wake_frames())
            await self.feed(silence(0.3))                 # chime 0.2 s → listening
        await self.feed(speech(seconds))
        await self.feed(silence(1.0))

    def spoken(self):
        return list(self.tts.spoken)


async def test_starts_muted_with_input_closed():
    r = Rig()
    assert r.state == State.MUTED and r.d.input_open is False
    await r.feed(wake_frames() + speech(1))
    assert r.state == State.MUTED and r.stt.calls == 0
    await r.enable()
    assert r.state == State.STANDBY and r.inputs == [True]


async def test_full_turn_then_follow_up_then_standby():
    r = Rig()
    await r.enable()
    r.client.reply("Two plus two ", "is four. Anything ", "else?")
    await r.say("what is two plus two")
    await r.settle()
    assert r.client.names() == ["create_session", "chat"]
    assert r.client.calls[1][1][1] == "what is two plus two"
    assert r.spoken() == ["Two plus two is four.", "Anything else?"]
    assert r.state == State.FOLLOW_UP
    assert len(r.d.latencies) == 1
    # follow-up: no wake word needed, same session
    r.client.reply("Sure.")
    await r.say("and three plus three", wake=False)
    await r.settle()
    assert r.client.names() == ["create_session", "chat", "chat"]
    assert r.client.calls[2][1][0] == r.client.calls[1][1][0]
    # 8 s of silence → standby
    await r.feed(silence(8.5))
    assert r.state == State.STANDBY


async def test_the_utterance_includes_speech_and_is_bounded():
    r = Rig()
    await r.enable()
    await r.say("hello", seconds=2.0)
    await r.settle()
    n = r.stt.lengths[0]
    assert 2.0 * 16000 <= n <= (2.0 + 0.32 + 0.8) * 16000          # speech + seed + endpoint silence
    assert len(r.d.utt) == 0 and r.d._recent == []                 # buffers released


async def test_wake_alone_never_acts():
    r = Rig()
    await r.enable()
    await r.feed(wake_frames() + silence(7))                        # no speech in the 6 s window
    assert r.state == State.STANDBY and r.client.calls == [] and r.stt.calls == 0


async def test_not_caught_low_confidence_or_filler():
    r = Rig()
    await r.enable()
    await r.say("open the pod bay doors", conf=0.2)
    await r.settle()
    assert r.spoken() == [SPOKEN["not_caught"]] and r.client.calls == [] and r.state == State.STANDBY
    await r.say("[BLANK_AUDIO]")
    await r.settle()
    assert r.client.calls == []


async def test_stop_listening_by_voice_closes_input_and_voice_cannot_resume():
    r = Rig()
    await r.enable()
    await r.say("Hey JARVIS, stop listening")
    await r.settle()
    assert r.state == State.MUTED and r.d.input_open is False and r.inputs == [True, False]
    assert r.client.calls == []
    await r.say("start listening")                                  # input closed: nothing happens
    assert r.stt.calls == 1 and r.state == State.MUTED
    await r.d.control("resume", "voice")                            # never by voice
    assert r.state == State.MUTED
    await r.d.control("resume", "ui")
    assert r.state == State.STANDBY


async def test_hard_stop_from_ui_while_speaking():
    r = Rig()
    await r.enable()
    r.client.gate, r.client.mid = asyncio.Event(), asyncio.Event()
    r.client.reply("First sentence. ", "Second sentence.")
    await r.say("tell me a story")
    await r.client.mid.wait()
    await asyncio.sleep(0.01)
    assert r.state == State.SPEAKING
    await r.d.control("stop_listening", "ui")
    assert r.state == State.MUTED and r.d.input_open is False
    assert "cancel" in r.client.names()
    assert r.sink.chunks == []                                      # flushed
    await r.settle()
    assert "Second sentence." not in r.spoken()


async def test_barge_in_by_wake_cancels_the_turn_and_listens():
    r = Rig()
    await r.enable()
    r.client.gate, r.client.mid = asyncio.Event(), asyncio.Event()
    r.client.reply("First sentence. ", "Second sentence.")
    await r.say("tell me a story")
    await r.client.mid.wait()
    await asyncio.sleep(0.01)
    assert r.state == State.SPEAKING
    await r.feed(wake_frames())
    assert r.state == State.LISTENING
    assert r.client.names().count("cancel") == 1 and r.d.counters["barge_ins"] == 1
    await r.settle()
    assert "Second sentence." not in r.spoken()


async def test_half_duplex_raises_the_wake_threshold_while_speaking():
    r = Rig(echo_mode="half_duplex", wake_score=0.6)
    await r.enable()
    r.client.gate, r.client.mid = asyncio.Event(), asyncio.Event()
    r.client.reply("First. ", "Second.")
    await r.say("hello")                                            # 0.6 ≥ 0.5 in standby: wakes
    await r.client.mid.wait()
    await asyncio.sleep(0.01)
    await r.feed(wake_frames())                                     # 0.6 < 0.8 while speaking: ignored
    assert r.state == State.SPEAKING and "cancel" not in r.client.names()
    assert r.d.status()["wake_threshold"] == 0.8
    r.wake.score = 0.85
    await r.feed(wake_frames())
    assert r.state == State.LISTENING and "cancel" in r.client.names()


async def test_stop_speaking_from_ui_goes_to_standby():
    r = Rig()
    await r.enable()
    r.client.gate, r.client.mid = asyncio.Event(), asyncio.Event()
    r.client.reply("First. ", "Second.")
    await r.say("hello")
    await r.client.mid.wait()
    await asyncio.sleep(0.01)
    await r.d.control("stop_speaking", "ui")
    assert r.state == State.STANDBY and "cancel" in r.client.names()


async def _converse_then_end(r, answer=None, conf=0.99):
    await r.enable()
    r.client.reply("Fine.")
    await r.say("how are you")
    await r.settle()
    await r.say("goodbye JARVIS", wake=False)
    await r.settle()
    assert r.state == State.AWAITING_CONFIRMATION and r.spoken()[-1] == QUESTION
    if answer is not None:
        r.stt.push(answer, conf)
        await r.feed(speech(0.8) + silence(1.0))
        await r.settle()


async def test_spoken_yes_saves():
    r = Rig()
    await _converse_then_end(r)
    r.stt.push("Yes, save it.", 0.97)
    await r.feed(speech(0.8) + silence(1.0))
    await r.settle()
    assert r.client.decisions() == [True] and r.spoken()[-1] == SPOKEN["saved"]
    assert r.state == State.STANDBY and r.d.session_id is None


@pytest.mark.parametrize("answer,conf", [("yes but wait", 0.99), ("no", 0.99), ("yes", 0.3), ("sure", 0.99),
                                         ("save", 0.99), ("yes please", 0.99), ("", None)])
async def test_anything_else_is_no(answer, conf):
    r = Rig()
    await _converse_then_end(r, answer, conf)
    assert r.client.decisions() == [False]
    assert r.spoken()[-1] == SPOKEN["not_saved"]


async def test_silence_after_the_question_is_no():
    r = Rig()
    await _converse_then_end(r)
    await r.feed(silence(10.5))
    await r.settle()
    assert r.client.decisions() == [False] and r.state == State.STANDBY


async def test_yes_that_ends_after_the_window_is_no():
    r = Rig()
    await _converse_then_end(r)
    await r.feed(silence(9.4))
    r.stt.push("yes", 0.99)
    await r.feed(speech(1.0) + silence(1.0))
    await r.settle()
    assert r.client.decisions() == [False]


async def test_stop_during_the_question_window_is_no():
    r = Rig()
    await _converse_then_end(r)
    await r.d.control("stop_listening", "ui")
    await r.settle()
    assert r.client.decisions() == [False] and r.state == State.MUTED


async def test_barge_in_while_the_question_is_spoken_is_no():
    r = Rig()
    await r.enable()
    r.client.reply("Fine.")
    await r.say("how are you")
    await r.settle()
    gate = asyncio.Event()
    real_synth = r.tts.synth

    def slow(sentence):
        if sentence == QUESTION:
            import time
            while not gate.is_set():
                time.sleep(0.005)
        return real_synth(sentence)

    r.tts.synth = slow
    await r.say("end conversation", wake=False)
    for _ in range(50):
        if r.state == State.SPEAKING:
            break
        await asyncio.sleep(0.01)
    assert r.state == State.SPEAKING
    await r.d.control("stop_speaking", "ui")
    gate.set()
    await r.settle()
    assert r.client.decisions() == [False] and r.state == State.STANDBY
    assert SPOKEN["not_saved"] not in r.spoken()                      # quiet


async def test_save_this_conversation_never_saves_by_itself():
    r = Rig()
    await r.enable()
    r.client.reply("Sure.")
    await r.say("hello")
    await r.settle()
    await r.say("save this conversation", wake=False)
    await r.settle()
    assert "decide" not in r.client.names() and r.state == State.AWAITING_CONFIRMATION


async def test_end_with_no_turns_asks_nothing():
    r = Rig()
    await r.enable()
    await r.say("goodbye JARVIS")
    await r.settle()
    assert r.client.calls == [] and r.state == State.STANDBY and r.spoken() == []
    r.d.session_id = "f" * 32
    r.client.end_reply = {"state": "discarded", "turns": 0, "question": None, "default": "no"}
    await r.say("end conversation")
    await r.settle()
    assert r.client.names() == ["end"] and r.d.session_id is None and r.state == State.STANDBY


async def test_remember_is_refused_without_the_llm():
    r = Rig()
    await r.enable()
    await r.say("remember that my locker code is 4412")
    await r.settle()
    assert r.client.calls == [] and r.spoken() == [REMEMBER_REPLY]


@pytest.mark.parametrize("code,key", [("session_busy", "busy"), ("busy", "busy"), ("ollama_unavailable", "model"),
                                      ("backend_unreachable", "backend"), ("internal_error", "error"),
                                      ("message_too_long", "too_long")])
async def test_errors_are_spoken_generically_then_standby(code, key):
    r = Rig()
    await r.enable()
    r.client.fail_next_chat(500, code)
    await r.say("hello")
    await r.settle()
    assert r.state == State.ERROR and r.spoken()[-1] == SPOKEN[key]
    await r.feed(silence(3.2))
    assert r.state == State.STANDBY


async def test_expired_session_is_replaced_once():
    r = Rig()
    await r.enable()
    r.client.fail_next_chat(404, "session_not_found")
    r.client.reply("Fresh.")
    await r.say("hello")
    await r.settle()
    assert r.client.names() == ["create_session", "chat", "create_session", "chat"]
    assert r.spoken() == ["Fresh."]


async def test_reply_text_is_made_speakable():
    r = Rig()
    await r.enable()
    r.client.reply("**JARVIS** here.\n```\nrm -rf /\n```\nDone.")
    await r.say("hello")
    await r.settle()
    joined = " ".join(r.spoken())
    assert "rm -rf" not in joined and "JARVIS" not in joined and "**" not in joined and "Done." in joined


async def test_status_has_only_fixed_fields():
    r = Rig()
    await r.enable()
    s = r.d.status()
    assert set(s) == {"state", "mic_open", "speaking", "echo_mode", "wake_engine", "wake_threshold", "stt_engine",
                      "tts_engine", "tts_voice", "error", "awaiting", "seq"}
    assert s["state"] == "standby" and s["mic_open"] is True and s["tts_voice"] == "af_heart"


async def test_control_loop_applies_ui_commands():
    r = Rig()
    await r.enable()
    r.d._running = True
    r.client.pending_commands = ["stop_listening"]
    task = asyncio.ensure_future(r.d.control_loop())
    for _ in range(50):
        if r.state == State.MUTED:
            break
        await asyncio.sleep(0.01)
    r.d._running = False
    await asyncio.wait_for(task, 1)
    assert r.state == State.MUTED and r.d.input_open is False


async def test_status_loop_pushes_changes():
    r = Rig()
    r.d._running = True
    task = asyncio.ensure_future(r.d.status_loop(interval_s=5))
    await asyncio.sleep(0.01)
    await r.enable()
    for _ in range(50):
        if r.client.statuses and r.client.statuses[-1]["state"] == "standby":
            break
        await asyncio.sleep(0.01)
    r.d._running = False
    r.d._changed.set()
    await asyncio.wait_for(task, 1)
    assert [s["state"] for s in r.client.statuses][:1] == ["muted"]
    assert r.client.statuses[-1]["state"] == "standby"


async def test_logs_never_hold_words_replies_or_session_ids(caplog):
    caplog.set_level(logging.DEBUG, logger="jarvis.voice")
    r = Rig()
    await r.enable()
    r.client.reply("ZEBRA reply sentence.")
    await r.say("PELICAN question words")
    await r.settle()
    r.client.fail_next_chat(500, "internal_error")
    await r.say("second", wake=False)
    await r.settle()
    text = caplog.text
    assert "state" in text
    for secret in ("ZEBRA", "PELICAN", r.client.calls[1][1][0]):
        assert secret not in text


async def test_run_feeds_a_source_and_stops_cleanly():
    from voice.audio_io import ArraySource
    import numpy as np
    r = Rig()
    await r.enable()
    r.client.reply("Hi there.")
    r.stt.push("hello", 0.99)
    audio = np.concatenate(wake_frames() + silence(0.3) + speech(1) + silence(1) + silence(0.5))

    async def hook(i):
        r.clock.t += 0.08
        if r.d._turn is not None:
            await r.d.wait_turn()

    await r.d.run(ArraySource(audio), realtime=False, frame_hook=hook)
    assert r.spoken() == ["Hi there."] and r.client.statuses
    assert r.d._running is False


async def test_backend_error_on_end_is_handled():
    r = Rig()
    await r.enable()
    r.client.reply("Fine.")
    await r.say("hello")
    await r.settle()
    r.client.errors["end"] = BackendError(0, "backend_unreachable")
    await r.say("goodbye JARVIS", wake=False)
    await r.settle()
    assert r.state == State.ERROR and r.spoken()[-1] == SPOKEN["backend"]


async def test_failed_save_is_never_reported_as_saved():
    r = Rig()
    await _converse_then_end(r)
    r.client.errors["decide"] = BackendError(503, "storage_unavailable")
    r.stt.push("yes", 0.99)
    await r.feed(speech(0.8) + silence(1.0))
    await r.settle()
    assert r.spoken()[-1] == SPOKEN["save_failed"]


async def test_a_sentence_synthesised_during_a_barge_in_is_never_played():
    """The barge-in lands while the first sentence is still being synthesised: its audio must be dropped."""
    import threading
    r = Rig()
    await r.enable()
    release = threading.Event()
    started = threading.Event()
    real = r.tts.synth

    def slow(sentence):
        started.set()
        release.wait(5)
        return real(sentence)

    r.tts.synth = slow
    r.client.reply("Only sentence.")
    await r.say("hello")
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.005)
    assert r.state == State.THINKING
    await r.d.control("stop_speaking", "ui")                       # barge-in before any audio
    release.set()
    await r.settle()
    assert r.state == State.STANDBY and r.sink.chunks == []
