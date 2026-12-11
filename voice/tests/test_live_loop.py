"""Run 6 S2: the WHOLE live loop with fake devices — wake / push-to-talk → listen → reply streamed from the REAL
backend (in-process, temporary database, fake Ollama) → spoken through SpeakerSink into a fake output stream →
barge-in → Stop in every form (key, web UI, voice) → quit / SIGINT. Proves that no device is opened (only the
injected fake openers run) and that no audio input/output library is imported (conftest blocks them).
Needs voice/requirements-voice-test.txt (a missing install fails here, never a silent skip)."""
from __future__ import annotations

import asyncio
import os
import signal
import sys
import threading
import time
from contextlib import asynccontextmanager

import httpx
import numpy as np
import pytest

from voice.audio_io import FRAME_SAMPLES, MicSource, SpeakerSink
from voice.backend_client import BackendClient
from voice.config import load_config
from voice.daemon import VoiceDaemon
from voice.live import KEYS, LiveSession, NoWake, pinned_version, preflight
from voice.state import State

from daemon_fakes import FakeSTT, FakeVAD
from test_daemon_backend import BASE, StreamingOllama
from test_daemon_backend import anyio_backend  # noqa: F401
from test_mic_source import FakeOpener
from test_speaker_sink import FakeOutOpener

from backend.config import Settings  # noqa: E402
from backend.main import create_app  # noqa: E402

pytestmark = pytest.mark.anyio

WAKE, SPEECH = 1000, 3000


def frames(level, seconds):
    return [np.full((FRAME_SAMPLES, 1), level, dtype=np.int16) for _ in range(max(1, round(seconds / 0.08)))]


class LevelWake:
    """Fires on the wake-level frames (the mic path turns 1000 into 999, so match a band)."""

    def __init__(self):
        self.resets = 0

    def process(self, frame):
        return 0.9 if 800 < float(np.abs(frame).mean()) < 2000 else 0.01

    def reset(self):
        self.resets += 1


class ToneTTS:
    """Audible (non-zero) fake speech: ``seconds`` of a constant level per sentence."""

    def __init__(self, seconds=0.1):
        self.seconds, self.spoken = seconds, []

    def synth(self, sentence):
        self.spoken.append(sentence)
        return np.full(int(24000 * self.seconds), 0.25, dtype=np.float32), 24000


class Device(threading.Thread):
    """The fake output device's audio thread: pulls 20 ms blocks in real time and records what it played."""

    def __init__(self, op):
        super().__init__(daemon=True)
        self.op, self.stop_ev, self.loud_blocks, self.blocks = op, threading.Event(), 0, 0

    def run(self):
        while not self.stop_ev.is_set():
            if self.op.callback is not None:
                out = self.op.pull(480)
                self.blocks += 1
                if np.any(out != 0.0):
                    self.loud_blocks += 1
            time.sleep(0.02)


class Keys:
    def __init__(self):
        self.q = asyncio.Queue()

    def press(self, line):
        self.q.put_nowait(line)

    def end(self):
        self.q.put_nowait(None)

    async def __aiter__(self):
        while True:
            line = await self.q.get()
            if line is None:
                return
            yield line


async def until(pred, timeout=5.0):
    t0 = time.monotonic()
    while not pred():
        if time.monotonic() - t0 > timeout:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


@asynccontextmanager
async def live(tmp_path, *, activation="push_to_talk", echo_mode="headphones", wake=None, tts_s=0.1):
    ollama = StreamingOllama()
    db = os.path.join(os.path.realpath(tmp_path), "data", "jarvis.db")
    app = create_app(Settings(db_path=db, voice_enabled=True, fallback_model=None),
                     transport=httpx.MockTransport(ollama))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        client = BackendClient(BASE, token=app.state.voice.token, transport=transport)
        page = httpx.AsyncClient(transport=transport, base_url=BASE)
        cfg = load_config(env={}, chime_s=0.0, endpoint_silence_ms=300, activation=activation, echo_mode=echo_mode,
                          follow_up_s=8.0)
        mic_op, out_op = FakeOpener(rate=16000, channels=1), FakeOutOpener(rate=24000, channels=1)
        mic = MicSource(allow_microphone=True, opener=mic_op)
        speaker = SpeakerSink(allow_audio=True, opener=out_op)
        tts = ToneTTS(tts_s)
        wake_engine = wake if wake is not None else (LevelWake() if activation != "push_to_talk" else NoWake())
        d = VoiceDaemon(cfg, client=client, wake=wake_engine, vad=FakeVAD(), stt=FakeSTT(), tts=tts, sink=speaker)
        session = LiveSession(d, mic, speaker, cfg=cfg, status_interval_s=0.05, command_wait_s=0.5)
        keys = Keys()
        device = Device(out_op)
        device.start()
        rig = type("Rig", (), dict(app=app, ollama=ollama, page=page, d=d, mic=mic, speaker=speaker, mic_op=mic_op,
                                   out_op=out_op, tts=tts, session=session, keys=keys, device=device))
        try:
            yield rig
        finally:
            device.stop_ev.set()
            device.join()
            await client.aclose()
            await page.aclose()


async def start(rig, **kw):
    task = asyncio.ensure_future(rig.session.run(rig.keys, **kw))
    await until(lambda: rig.session.ready is not None and rig.session.ready.is_set())
    return task


async def key(rig, line):
    rig.keys.press(line)
    n = rig.session.counters["keys"] + 1
    await until(lambda: rig.session.counters["keys"] >= n)
    await asyncio.sleep(0.02)


async def feed(rig, blocks):
    for b in blocks:
        rig.mic_op.push(b)
        await until(lambda: rig.mic.queued < 32)
    await until(lambda: rig.mic.queued == 0)
    await asyncio.sleep(0.05)


async def say(rig, words, *, wake=False):
    rig.d.stt.push(words, 0.99)
    if wake:
        await feed(rig, frames(WAKE, 0.08) + frames(0, 0.16))
    await feed(rig, frames(SPEECH, 1.0) + frames(0, 0.6))


def no_audio_library_loaded():
    return not any(m.split(".")[0] in ("sounddevice", "_sounddevice", "pyaudio", "soundcard") for m in sys.modules)


async def test_the_whole_live_loop_with_fake_devices(tmp_path):
    async with live(tmp_path) as rig:
        task = await start(rig)
        assert rig.d.sm.state == State.MUTED and rig.mic_op.calls == 0          # muted: the microphone is closed
        assert rig.out_op.calls == 1 and rig.out_op.stream.started             # the (fake) speaker is open
        await key(rig, "")                                                     # talk while muted: nothing
        assert rig.d.sm.state == State.MUTED and rig.mic_op.calls == 0 and not rig.mic.is_open

        await key(rig, "r")                                                    # resume: the key, never by voice
        assert rig.d.sm.state == State.STANDBY and rig.mic.is_open and rig.mic_op.stream.started

        # push-to-talk → listen → streamed reply → spoken through the speaker → follow-up
        rig.ollama.replies = [["Two plus two ", "is four."]]
        await key(rig, "")
        await say(rig, "tell me about two plus two")
        await until(lambda: rig.d.sm.state == State.FOLLOW_UP)
        assert rig.tts.spoken == ["Two plus two is four."]
        assert rig.device.loud_blocks > 0 and rig.speaker.pending_seconds == 0.0   # it really played out
        sid = rig.d.session_id
        view = (await rig.page.get(f"/sessions/{sid}")).json()
        assert [m["content"] for m in view["messages"]] == ["tell me about two plus two", "Two plus two is four."]

        # barge-in by key while a long sentence is playing: the queued audio is dropped at once
        rig.tts.seconds = 5.0
        rig.ollama.replies = [["This is a very long answer that keeps going."]]
        await say(rig, "tell me a story")                                      # follow-up window: no key needed
        await until(lambda: rig.d.sm.state == State.SPEAKING and rig.speaker.pending_seconds > 1.0)
        t0 = time.perf_counter()
        await key(rig, "x")
        assert rig.speaker.pending_seconds == 0.0 and time.perf_counter() - t0 < 0.5
        assert rig.d.sm.state == State.STANDBY and rig.d.counters["barge_ins"] == 1
        loud = rig.device.loud_blocks
        await asyncio.sleep(0.1)
        assert rig.device.loud_blocks == loud                                   # silence after the flush

        # Stop by key: the microphone stream is really closed
        await key(rig, "s")
        assert rig.d.sm.state == State.MUTED and not rig.mic.is_open and rig.mic_op.stream.closed
        pub = (await rig.page.get("/voice/status")).json()
        await until(lambda: rig.d.status()["mic_open"] is False)

        # Stop from the web UI (through the backend's command long-poll)
        await key(rig, "r")
        assert rig.mic.is_open
        r = await rig.page.post("/voice/control", json={"action": "stop_listening"}, headers={"Origin": BASE})
        assert r.status_code == 200
        await until(lambda: rig.d.sm.state == State.MUTED)
        assert not rig.mic.is_open
        for _ in range(100):
            pub = (await rig.page.get("/voice/status")).json()
            if pub["status"] and pub["status"]["state"] == "muted":
                break
            await asyncio.sleep(0.02)
        assert pub["status"]["state"] == "muted" and pub["status"]["mic_open"] is False

        # Stop by voice
        await key(rig, "r")
        await key(rig, "")
        await say(rig, "stop listening")
        await until(lambda: rig.d.sm.state == State.MUTED)
        assert not rig.mic.is_open

        # quit: the session is ended with No, the speaker and the microphone are closed
        await key(rig, "q")
        await asyncio.wait_for(task, 5)
        assert rig.session.shut_down and not rig.speaker.is_open and rig.out_op.stream.closed
        assert (await rig.page.get(f"/sessions/{sid}")).status_code == 404     # decided No: erased
        assert (await rig.page.get("/conversations")).json()["items"] == []    # nothing saved
        assert rig.mic_op.calls >= 1 and no_audio_library_loaded()


async def test_wake_word_activation_and_push_to_talk_key_ignored(tmp_path):
    async with live(tmp_path, activation="wake_word") as rig:
        task = await start(rig, start_listening=True)
        await key(rig, "")                                                     # talk key: wake word mode only
        assert rig.d.sm.state == State.STANDBY and rig.session.counters["ignored_keys"] == 1
        rig.ollama.replies = [["Hello there."]]
        await say(rig, "hello", wake=True)
        await until(lambda: rig.d.sm.state == State.FOLLOW_UP)
        assert rig.tts.spoken == ["Hello there."]
        rig.keys.end()                                                         # end of input = quit
        await asyncio.wait_for(task, 5)
        assert rig.session.shut_down and no_audio_library_loaded()


async def test_push_to_talk_mode_ignores_wake_sounds(tmp_path):
    async with live(tmp_path) as rig:
        task = await start(rig, start_listening=True)
        await feed(rig, frames(WAKE, 0.08) + frames(SPEECH, 1.0) + frames(0, 0.6))
        assert rig.d.sm.state == State.STANDBY and rig.d.stt.calls == 0        # nothing was captured
        await key(rig, "q")
        await asyncio.wait_for(task, 5)


async def test_push_to_talk_while_speaking_barges_in_then_listens(tmp_path):
    async with live(tmp_path, tts_s=5.0) as rig:
        task = await start(rig, start_listening=True)
        rig.ollama.replies = [["A long reply sentence."]]
        await key(rig, "")
        await say(rig, "question")
        await until(lambda: rig.d.sm.state == State.SPEAKING)
        await key(rig, "")
        assert rig.speaker.pending_seconds <= 0.2            # the 5 s reply is dropped; only the wake chime queued
        assert rig.d.sm.state in (State.WAKE_DETECTED, State.LISTENING) and rig.d.counters["barge_ins"] == 1
        await key(rig, "q")
        await asyncio.wait_for(task, 5)


async def test_half_duplex_waits_for_playback_and_drops_echo_frames(tmp_path):
    async with live(tmp_path, echo_mode="half_duplex", tts_s=0.4) as rig:
        rig.session.guard_s = 0.5
        task = await start(rig, start_listening=True)
        rig.ollama.replies = [["Short reply."]]
        await key(rig, "")
        await say(rig, "question")
        await until(lambda: rig.d.sm.state == State.SPEAKING)
        await until(lambda: rig.d.sm.state == State.FOLLOW_UP)
        assert rig.speaker.pending_seconds == 0.0                              # played out before follow-up
        await feed(rig, frames(SPEECH, 0.24))                                  # inside the guard: dropped
        assert rig.session.counters["guard_dropped"] >= 1 and rig.d.sm.state == State.FOLLOW_UP
        await key(rig, "q")
        await asyncio.wait_for(task, 5)


async def test_sigint_shuts_down_cleanly(tmp_path):
    async with live(tmp_path) as rig:
        task = await start(rig, install_signals=True, start_listening=True)
        rig.ollama.replies = [["Kept."]]
        await key(rig, "")
        await say(rig, "first")
        await until(lambda: rig.d.sm.state == State.FOLLOW_UP)
        sid = rig.d.session_id
        os.kill(os.getpid(), signal.SIGINT)                                    # handled by the loop, not pytest
        await asyncio.wait_for(task, 5)
        assert rig.session.shut_down and not rig.mic.is_open and not rig.speaker.is_open
        assert rig.mic_op.stream.closed and rig.out_op.stream.closed
        assert (await rig.page.get(f"/sessions/{sid}")).status_code == 404
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler   # handler removed again


def test_keys_cover_every_stop_form_and_never_resume_by_voice():
    assert KEYS["s"] == "stop_listening" and KEYS["x"] == "stop_speaking" and KEYS["r"] == "resume"
    assert KEYS[""] == "talk" and KEYS["q"] == "quit"


# ------------------------------------------------------------------ preflight (refuses before any device)
class Cfg:
    allow_microphone = True


def test_preflight_refuses_without_permission_marker_or_pinned_library(tmp_path):
    want = pinned_version()
    assert want
    no = type("C", (), {"allow_microphone": False})()
    probs = preflight(no, prefix=str(tmp_path), version_of=lambda lib: None)
    assert len(probs) == 3 and "JARVIS_VOICE_ALLOW_MICROPHONE=1" in probs[0]
    (tmp_path / ".jarvis-live-setup").write_text("installed")
    assert preflight(Cfg(), prefix=str(tmp_path), version_of=lambda lib: want) == []
    wrong = preflight(Cfg(), prefix=str(tmp_path), version_of=lambda lib: "0.0.1")
    assert len(wrong) == 1 and want in wrong[0]

    def bad_token():
        raise PermissionError("no")

    probs = preflight(Cfg(), prefix=str(tmp_path), version_of=lambda lib: want, token_reader=bad_token,
                      models_check=lambda: ["missing"])
    assert len(probs) == 2


def test_live_main_refuses_without_the_permission_flag(monkeypatch, capsys):
    from voice import daemon

    monkeypatch.delenv("JARVIS_VOICE_ALLOW_MICROPHONE", raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("must refuse before asking"))
    assert daemon.main(["--echo", "speakers"]) == 2
    out = capsys.readouterr().out
    assert "Live voice not started" in out and "JARVIS_VOICE_ALLOW_MICROPHONE=1" in out
    assert no_audio_library_loaded()
