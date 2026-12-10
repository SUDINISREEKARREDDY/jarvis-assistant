"""Run 6 S1 (exception E6): reasoning text is never spoken.

The daemon runs against the REAL backend (in-process, temporary database) whose fake Ollama streams the way
qwen3:4b on Ollama 0.34.2 really does with ``"think": false``: reasoning WITHOUT an opening ``<think>``, a stray
``</think>``, then the answer (deliverables/RUN5_REPORT.md §5). Every sentence handed to the TTS is recorded by
``FakeTTS``; none may contain reasoning, and the answer must still be spoken. Needs
voice/requirements-voice-test.txt (a missing install fails here, never a silent skip).
"""
from __future__ import annotations

import asyncio

import pytest

from voice.state import State

from test_daemon_backend import say, settle, stack  # noqa: F401  (anyio_backend fixture comes with it)
from test_daemon_backend import anyio_backend  # noqa: F401

pytestmark = pytest.mark.anyio

REASONING = ("Okay, the user is asking about the capital of Australia. Let me recall. "
             "Sydney is the largest city, but the capital is Canberra. I should keep it short.")
REASONING_WORDS = ("Okay", "user", "recall", "Sydney", "think", "short")


def word_chunks(text):
    return [w + " " for w in text.split(" ")]


@pytest.mark.parametrize("reply", [
    word_chunks(REASONING) + ["\n</think>\n\n", "Canberra", " is the capital", " of Australia."],          # no opener
    ["<think>\n"] + word_chunks(REASONING) + ["\n</think>\n\n", "Canberra is the capital of Australia."],   # opener
    word_chunks(REASONING) + ["\n</th", "ink", ">\n\nCanberra is the capital of Australia."],               # split tag
], ids=["no-opener", "opener", "split-tag"])
async def test_reasoning_is_never_spoken(tmp_path, reply):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        ollama.replies = [reply]
        await say(d, "what is the capital of Australia")
        await settle(d)
        assert d.tts.spoken == ["Canberra is the capital of Australia."]
        assert not any(w in s for s in d.tts.spoken for w in REASONING_WORDS)
        view = (await page.get(f"/sessions/{d.session_id}")).json()
        assert view["messages"][1]["content"] == "Canberra is the capital of Australia."


async def test_stop_during_reasoning_speaks_nothing_and_keeps_nothing(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        ollama.replies = [["Kept."], word_chunks(REASONING) + ["\n</think>\n\nNever spoken."]]
        await say(d, "first")
        await settle(d)
        ollama.gate, ollama.mid = asyncio.Event(), asyncio.Event()
        await say(d, "second", wake=False)
        await ollama.mid.wait()                         # the model is still "reasoning"
        await d.control("stop_speaking", "ui")
        await settle(d)
        assert d.sm.state == State.STANDBY
        assert d.tts.spoken == ["Kept."]
        view = (await page.get(f"/sessions/{d.session_id}")).json()
        assert [m["content"] for m in view["messages"]] == ["first", "Kept."]
        ollama.gate.set()
