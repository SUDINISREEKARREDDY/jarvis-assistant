"""A simulated long voice conversation (Run 8, W3): fake devices and engines, the injected clock, the real daemon.

Every 80 ms frame moves the clock by 0.08 s, so two hours are 90,000 frames. A seeded driver asks questions, stays
silent, interrupts, stops, resumes, ends conversations and injects failures (backend, speech output, transcription).
After every frame the invariants are checked. Not collected as a test; used by test_soak.py."""
from __future__ import annotations

import asyncio
import gc
import random
import tracemalloc
from typing import Any, Dict, List

import numpy as np

from daemon_fakes import FakeVAD, FakeWake, FrameClock, silence, speech, wake_frames
from fuzz_voice import check_transition
from voice.audio_io import AudioSink
from voice.backend_client import BackendError
from voice.config import load_config
from voice.daemon import VoiceDaemon
from voice.state import State
from voice.stt import Transcript

MAX_TURNS = 200                        # the backend's MAX_TURNS_PER_SESSION


class Boom(RuntimeError):
    pass


class SoakSTT:
    def __init__(self) -> None:
        self.next: Any = ("", None)

    def transcribe(self, pcm: np.ndarray) -> Transcript:
        if isinstance(self.next, Exception):
            raise self.next
        return Transcript(self.next[0], self.next[1], "fake", 0.0)


class SoakTTS:
    def __init__(self) -> None:
        self.fail = False
        self.sentences = 0

    def synth(self, sentence: str):
        self.sentences += 1
        if self.fail:
            self.fail = False
            raise Boom("speech output failed")
        return np.zeros(240, dtype=np.float32), 24000


class CountingSink(AudioSink):
    def __init__(self) -> None:
        self.plays = self.flushes = 0

    def play(self, audio, sample_rate) -> None:
        self.plays += 1

    def flush(self) -> None:
        self.flushes += 1

    def close(self) -> None:
        pass


class SoakClient:
    """A scripted backend that keeps the real one's rules: 200 turns per session, cancel, end, decide once."""

    def __init__(self, r: random.Random) -> None:
        self.r = r
        self.turns: Dict[str, int] = {}
        self.n = 0
        self.hold = False                     # the next reply waits after its first sentence
        self.fail: str = ""
        self.gate = asyncio.Event()
        self.cancelled = False
        self.sid_ended = None
        self.max_turns_seen = self.session_full = self.saved = self.discarded = 0

    async def agent(self, text: str) -> Dict[str, Any]:
        if text.startswith("tool"):
            return {"kind": "tool", "speech": "It is ten o'clock.", "code": "ok"}
        if text.startswith("agent down"):
            raise BackendError(503, "agent_unavailable")
        return {"kind": "chat"}

    async def create_session(self) -> str:
        self.n += 1
        sid = f"{self.n:032x}"
        self.turns = {sid: 0}                 # the daemon holds one session at a time
        return sid

    async def chat_stream(self, sid: str, message: str):
        if self.fail:
            code, self.fail = self.fail, ""
            if code == "session_not_found":
                self.turns.pop(sid, None)
            raise BackendError(503, code)
        if sid not in self.turns:
            raise BackendError(404, "session_not_found")
        if self.turns[sid] >= MAX_TURNS:
            self.session_full += 1
            raise BackendError(409, "session_full")
        self.cancelled = False
        yield "start", {"session_id": sid, "turn": self.turns[sid] + 1}
        yield "delta", {"text": "First sentence here. "}
        yield "delta", {"text": "Second "}
        if self.hold:
            self.hold = False
            self.gate.clear()
            await self.gate.wait()
        if self.cancelled:
            yield "cancelled", {"session_id": sid, "turn": self.turns[sid]}
            return
        yield "delta", {"text": "sentence."}
        self.turns[sid] += 1
        self.max_turns_seen = max(self.max_turns_seen, self.turns[sid])
        yield "done", {"response": "First sentence here. Second sentence."}

    async def cancel(self, sid: str) -> bool:
        self.cancelled = True
        self.gate.set()
        return True

    async def end(self, sid: str) -> Dict[str, Any]:
        if self.turns.get(sid, 0) == 0:
            self.turns.pop(sid, None)
            return {"state": "discarded", "turns": 0, "question": None, "default": "no"}
        self.sid_ended = sid
        return {"state": "ended", "turns": self.turns[sid], "question": "Would you like to save this conversation?"}

    async def decide(self, sid: str, save: bool) -> Dict[str, Any]:
        assert self.sid_ended == sid, "a decision without the question"
        self.sid_ended = None
        self.turns.pop(sid, None)
        if save:
            self.saved += 1
            return {"saved": True}
        self.discarded += 1
        return {"saved": False, "discarded": True}


class Soak:
    def __init__(self, seed: int, *, check=True) -> None:
        self.r = random.Random(seed)
        self.clock = FrameClock()
        self.client = SoakClient(self.r)
        self.stt, self.tts, self.sink = SoakSTT(), SoakTTS(), CountingSink()
        self.inputs_open = False
        self.d = VoiceDaemon(load_config(env={}, echo_mode="headphones"), client=self.client, wake=FakeWake(),
                             vad=FakeVAD(), stt=self.stt, tts=self.tts, sink=self.sink, clock=self.clock,
                             on_input=self._on_input)
        self._daemon_change = self.d.sm.on_change
        self.d.sm.on_change = self._change
        self.transitions = 0
        self.counts: Dict[str, int] = {}
        self.expected_saves = 0

    def _on_input(self, open_: bool) -> None:
        self.inputs_open = open_

    def _change(self, src: State, dst: State, reason: str) -> None:
        check_transition(src, dst, reason)
        self.transitions += 1
        self._daemon_change(src, dst, reason)

    def invariants(self) -> None:
        d = self.d
        assert d.input_open is (d.sm.state != State.MUTED) and self.inputs_open is d.input_open
        assert len(d.preroll) <= d.preroll.capacity == 32000 and d.preroll.nbytes == 64000
        assert len(d.utt) <= d.utt.capacity == 480000 and len(d._recent) <= 10 and d._pending.size < 512
        if d.sm.state == State.MUTED:
            assert len(d.preroll) == 0 and len(d.utt) == 0 and not d._recent, "audio kept while muted"

    async def feed(self, frames: List[np.ndarray]) -> None:
        for f in frames:
            self.clock.t += 0.08
            await self.d.process_frame(f)
            self.invariants()
            await asyncio.sleep(0)

    async def settle(self) -> None:
        await asyncio.wait_for(self.d.wait_turn(), 30)
        self.invariants()

    async def until(self, state: State) -> bool:
        for _ in range(2000):
            if self.d.sm.state == state:
                return True
            await asyncio.sleep(0.0005)
        return False

    async def utter(self, text: str, conf=0.99, seconds: float = 0.5) -> None:
        self.stt.next = (text, conf)
        if self.d.sm.state == State.STANDBY:
            await self.feed(wake_frames() + silence(0.3))
        await self.feed(speech(seconds) + silence(0.8))

    async def step(self) -> None:
        r, d = self.r, self.d
        if d.sm.state == State.MUTED:
            await self.feed(silence(r.choice([0.2, 2.0])))
            await d.control("resume", r.choice(["ui", "hotkey"]))
        kind = r.choices(["ask", "tool", "hold_wake", "hold_stop_speaking", "hold_mute", "hold_ptt", "mute_voice", "mute_ui",
                          "unclear", "long", "idle", "end_yes", "end_no", "end_silence", "end_mute", "backend_error",
                          "session_lost", "tts_error", "stt_error", "wake_only", "ui_end"],
                         weights=[60, 8, 5, 5, 3, 3, 2, 3, 4, .3, 3, .5, .5, .5, .3, 2, 1, 1, 1, 3, .3])[0]
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if kind == "ask":
            await self.utter("what is two plus two")
            await self.settle()
        elif kind == "tool":
            await self.utter(r.choice(["tool time", "agent down please"]))
            await self.settle()
        elif kind.startswith("hold_"):
            self.client.hold = True
            await self.utter("tell me a long story")
            if await self.until(State.SPEAKING):
                if kind == "hold_wake":
                    await self.feed(wake_frames())                # "hey JARVIS" while it speaks
                elif kind == "hold_stop_speaking":
                    await d.control("stop_speaking", "ui")
                elif kind == "hold_mute":
                    await d.control("stop_listening", r.choice(["ui", "hotkey"]))
                    assert d.sm.state == State.MUTED
                else:
                    await d.push_to_talk()
            self.client.hold = False
            self.client.gate.set()
            await self.settle()
        elif kind == "mute_voice":
            await self.feed(silence(12))                          # out of an error hold or a follow-up window
            await self.utter("stop listening")
            await self.settle()
            assert d.sm.state == State.MUTED
            await self.utter("start listening")                    # never resumes by voice
            assert d.sm.state == State.MUTED
        elif kind == "mute_ui":
            await d.control("stop_listening", "ui")
            assert d.sm.state == State.MUTED
        elif kind == "unclear":
            await self.utter(*r.choice([("", None), ("mm", 0.1), ("hello there", 0.2)]))
            await self.settle()
        elif kind == "long":
            await self.utter("a very long request", seconds=31.0)
            await self.settle()
        elif kind == "idle":
            await self.feed(silence(r.uniform(1, 20)))
        elif kind == "backend_error":
            self.client.fail = r.choice(["ollama_unavailable", "backend_unreachable", "session_busy", "internal_error"])
            await self.utter("what is two plus two")
            await self.settle()
            self.client.fail = ""
            if d.sm.state == State.ERROR and r.random() < 0.5:    # Run 9: "stop listening" is heard here too
                await self.utter("stop listening")
                assert d.sm.state == State.MUTED
        elif kind == "session_lost":
            self.client.fail = "session_not_found"
            await self.utter("what is two plus two")
            await self.settle()
            self.client.fail = ""
        elif kind == "tts_error":
            self.tts.fail = True
            await self.utter("what is two plus two")
            await self.settle()
            self.tts.fail = False
            await self.recovers()
        elif kind == "stt_error":
            if d.sm.state == State.STANDBY:
                await self.feed(wake_frames() + silence(0.3))
            self.stt.next = Boom("transcription failed")
            await self.feed(speech(0.5) + silence(0.8))
            await self.settle()
            await self.recovers()
        elif kind == "wake_only":
            if d.sm.state == State.STANDBY:
                before = d.counters["turns"]
                await self.feed(wake_frames() + silence(7.0))
                assert d.sm.state == State.STANDBY and d.counters["turns"] == before
        elif kind == "ui_end":
            await d.control("end_conversation", "ui")
            await self.settle()
            await self.feed(silence(11))
        else:                                                    # end_*
            await self.utter("goodbye")
            await self.settle()
            if d.sm.state == State.AWAITING_CONFIRMATION:
                if kind == "end_yes":
                    await self.utter("yes")
                    self.expected_saves += 1
                elif kind == "end_no":
                    await self.utter(r.choice(["no", "yes but no", "maybe"]))
                elif kind == "end_silence":
                    await self.feed(silence(11))
                else:
                    await d.control("stop_listening", "ui")
                await self.settle()
                assert d.session_id is None and self.client.saved == self.expected_saves

    async def recovers(self) -> None:
        """After a failure the daemon is back in standby within the error hold plus the follow-up time."""
        await self.feed(silence(12))
        assert self.d.sm.state in (State.STANDBY, State.MUTED), f"stuck in {self.d.sm.state.value}"

    async def run(self, simulated_s: float, samples: int = 12) -> Dict[str, Any]:
        """Runs the conversation; returns counts and the traced memory after each twelfth of it."""
        start = self.clock.t
        mem: List[int] = []
        tracemalloc.start()
        try:
            await self.d.control("resume", "ui")
            for i in range(1, samples + 1):
                while self.clock.t < start + simulated_s * i / samples:
                    await self.step()
                gc.collect()
                mem.append(tracemalloc.get_traced_memory()[0])
            top = tracemalloc.take_snapshot().statistics("lineno")[:8]
        finally:
            tracemalloc.stop()
        return {"simulated_s": round(self.clock.t - start), "transitions": self.transitions,
                "turns": self.d.counters["turns"], "counters": dict(self.d.counters), "steps": dict(self.counts),
                "memory_bytes": mem, "max_turns_in_a_session": self.client.max_turns_seen,
                "session_full": self.client.session_full, "saved": self.client.saved,
                "discarded": self.client.discarded, "top": [str(t)[-140:] for t in top]}
