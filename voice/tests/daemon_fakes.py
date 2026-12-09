"""Fakes for the daemon tests: engines driven by marker audio, a scripted backend client, a frame clock.

Marker audio (int16, 16 kHz, 80 ms frames):
* WAKE frames  = constant 1000  → FakeWake scores ``wake_score`` (VAD sees silence: 1000/32768 < 0.05)
* SPEECH frames = constant 3000 → FakeVAD speech probability 0.9
* SILENCE frames = zeros
"""
from __future__ import annotations

import asyncio
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from voice.audio_io import FRAME_SAMPLES
from voice.backend_client import BackendError
from voice.stt import Transcript

WAKE_LEVEL, SPEECH_LEVEL = 1000, 3000


def frames(level: int, seconds: float) -> List[np.ndarray]:
    n = max(1, round(seconds / 0.08))
    return [np.full(FRAME_SAMPLES, level, dtype=np.int16) for _ in range(n)]


def wake_frames() -> List[np.ndarray]:
    return frames(WAKE_LEVEL, 0.08)


def speech(seconds: float = 1.0) -> List[np.ndarray]:
    return frames(SPEECH_LEVEL, seconds)


def silence(seconds: float = 1.0) -> List[np.ndarray]:
    return frames(0, seconds)


class FrameClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeWake:
    def __init__(self, score: float = 0.9) -> None:
        self.score = score
        self.resets = 0

    def process(self, frame: np.ndarray) -> float:
        return self.score if int(np.abs(frame).mean()) == WAKE_LEVEL else 0.01

    def reset(self) -> None:
        self.resets += 1


class FakeVAD:
    def __init__(self) -> None:
        self.resets = 0

    def chunk_prob(self, chunk: np.ndarray) -> float:
        return 0.9 if float(np.abs(chunk).mean()) > 0.05 else 0.0

    def reset(self) -> None:
        self.resets += 1


class FakeSTT:
    """Returns the scripted transcripts in order (text, confidence)."""

    def __init__(self, *items: Tuple[str, Optional[float]]) -> None:
        self.items: Deque[Tuple[str, Optional[float]]] = deque(items)
        self.calls = 0
        self.lengths: List[int] = []

    def push(self, text: str, confidence: Optional[float] = 0.99) -> None:
        self.items.append((text, confidence))

    def transcribe(self, pcm: np.ndarray) -> Transcript:
        self.calls += 1
        self.lengths.append(int(pcm.size))
        text, conf = self.items.popleft() if self.items else ("", None)
        return Transcript(text, conf, "fake", 0.0)


class FakeTTS:
    def __init__(self) -> None:
        self.spoken: List[str] = []

    def synth(self, sentence: str):
        self.spoken.append(sentence)
        return np.zeros(240, dtype=np.float32), 24000


class FakeClient:
    """Stands in for BackendClient. Replies are lists of deltas; a ``gate`` holds the reply after the
    first delta until released (or cancelled)."""

    def __init__(self) -> None:
        self.replies: Deque[Any] = deque()
        self.calls: List[Tuple[str, Any]] = []
        self.sessions = 0
        self.statuses: List[Dict[str, Any]] = []
        self.pending_commands: List[str] = []
        self.gate: Optional[asyncio.Event] = None
        self.mid: Optional[asyncio.Event] = None
        self.cancelled = asyncio.Event()
        self.end_reply: Dict[str, Any] = {"state": "ended", "turns": 1,
                                          "question": "Would you like to save this conversation?", "default": "no"}
        self.decide_reply: Dict[str, Any] = {"saved": True}
        self.errors: Dict[str, BackendError] = {}
        self.turns = 0
        # Run 5: /voice/agent. Replies default to {"kind": "chat"}; calls are kept apart from ``calls`` so the
        # session-flow assertions of the Run 4 tests stay exactly as they were.
        self.agent_replies: Deque[Any] = deque()
        self.agent_calls: List[str] = []

    def reply(self, *deltas: str) -> None:
        self.replies.append(list(deltas))

    def fail_next_chat(self, status: int, code: str) -> None:
        self.replies.append(BackendError(status, code))

    async def agent(self, text: str) -> Dict[str, Any]:
        self.agent_calls.append(text)
        item = self.agent_replies.popleft() if self.agent_replies else {"kind": "chat"}
        if isinstance(item, BackendError):
            raise item
        return item

    async def create_session(self) -> str:
        self.sessions += 1
        self.calls.append(("create_session", None))
        if "create_session" in self.errors:
            raise self.errors.pop("create_session")
        return f"{self.sessions:032x}"

    async def chat_stream(self, session_id: str, message: str):
        self.calls.append(("chat", (session_id, message)))
        item = self.replies.popleft() if self.replies else ["OK."]
        if isinstance(item, BackendError):
            raise item
        yield "start", {"session_id": session_id, "turn": self.turns + 1}
        for i, d in enumerate(item):
            if self.cancelled.is_set():
                yield "cancelled", {"session_id": session_id, "turn": self.turns}
                return
            yield "delta", {"text": d}
            if i == 0 and self.gate is not None:
                if self.mid is not None:
                    self.mid.set()
                await self.gate.wait()
        if self.cancelled.is_set():
            yield "cancelled", {"session_id": session_id, "turn": self.turns}
            return
        self.turns += 1
        yield "done", {"response": "".join(item), "turn": self.turns, "session_id": session_id}

    async def cancel(self, session_id: str) -> bool:
        self.calls.append(("cancel", session_id))
        self.cancelled.set()
        if self.gate is not None:
            self.gate.set()
        return True

    async def end(self, session_id: str) -> Dict[str, Any]:
        self.calls.append(("end", session_id))
        if "end" in self.errors:
            raise self.errors.pop("end")
        return dict(self.end_reply)

    async def decide(self, session_id: str, save: bool) -> Dict[str, Any]:
        self.calls.append(("decide", (session_id, save)))
        if "decide" in self.errors:
            raise self.errors.pop("decide")
        return dict(self.decide_reply) if save else {"saved": False, "discarded": True}

    async def push_status(self, status: Dict[str, Any]) -> None:
        self.statuses.append(dict(status))

    async def commands(self, wait_s: float = 10.0) -> List[str]:
        out, self.pending_commands = self.pending_commands, []
        if not out:
            await asyncio.sleep(0.01)
        return out

    def names(self) -> List[str]:
        return [c[0] for c in self.calls]

    def decisions(self) -> List[bool]:
        return [c[1][1] for c in self.calls if c[0] == "decide"]
