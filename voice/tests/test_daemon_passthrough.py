"""Run 8 U1 (E7) end to end: the voice daemon speaks the FIRST sentence while the model is still writing.

The daemon runs against the REAL JARVIS backend in-process, whose Ollama is a fake streaming server that pauses
after the first sentence. httpx's ``ASGITransport`` delivers a response body only at the end, so this file uses a
small streaming ASGI transport (``voice.demo_file_conversation.StreamingASGITransport``) that hands each body chunk to the client as the app sends it, as a real
socket would. No port, no audio device, no real model.

* model listed in ``stream_passthrough_models``: the first sentence reaches the TTS while the model is paused;
* model NOT listed (the E6 hold-back): nothing is spoken until the model has finished;
* in both cases the spoken text, the saved transcript and the final reply are the same.
* a full stop at the very end of what has arrived is not yet a finished sentence (see CHUNKS).
"""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
import httpx
import pytest

from voice.audio_io import MemorySink
from voice.backend_client import BackendClient
from voice.config import load_config
from voice.daemon import VoiceDaemon
from voice.demo_file_conversation import StreamingASGITransport
from voice.state import State

from daemon_fakes import FakeSTT, FakeTTS, FakeVAD, FakeWake, FrameClock, silence, speech, wake_frames

from backend.config import Settings  # noqa: E402
from backend.main import create_app  # noqa: E402

pytestmark = pytest.mark.anyio
BASE = "http://127.0.0.1:8001"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class PausingOllama:
    """Fake Ollama streaming /api/chat: sends ``chunks``; after the first one it waits for ``release``."""

    def __init__(self, chunks) -> None:
        self.chunks = list(chunks)
        self.mid, self.release = asyncio.Event(), asyncio.Event()
        self.finished = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b-instruct-2507-q4_K_M"}]})
        assert json.loads(request.content)["stream"] is True

        async def body():
            for i, c in enumerate(self.chunks):
                yield (json.dumps({"message": {"role": "assistant", "content": c}, "done": False}) + "\n").encode()
                if i == 0:
                    self.mid.set()
                    await self.release.wait()
            yield (json.dumps({"message": {"content": ""}, "done": True, "done_reason": "stop",
                               "prompt_eval_count": 10, "eval_count": 5}) + "\n").encode()
            self.finished = True

        return httpx.Response(200, content=body())


MODEL = "qwen3:4b-instruct-2507-q4_K_M"
# The model pauses after the first token of the SECOND sentence, as real token streams look ("...Canberra." then
# " It"). The sentence splitter needs one character after the full stop to know the sentence ended (it must not
# cut "Dr." or "3.5"), and the filter holds trailing spaces back, so the first sentence is complete for the daemon
# when the next token arrives (about one token, tens of milliseconds, after the full stop).
CHUNKS = ["The capital of Australia is Canberra. It", " is in the Australian Capital Territory."]


@asynccontextmanager
async def stack(tmp_path, listed):
    ollama = PausingOllama(CHUNKS)
    db = os.path.join(os.path.realpath(tmp_path), "data", "jarvis.db")
    settings = Settings(db_path=db, voice_enabled=True, primary_model=MODEL, fallback_model=None,
                        stream_passthrough_models=listed)
    app = create_app(settings, transport=httpx.MockTransport(ollama))
    async with app.router.lifespan_context(app):
        transport = StreamingASGITransport(app)
        client = BackendClient(BASE, token=app.state.voice.token, transport=transport)
        page = httpx.AsyncClient(transport=transport, base_url=BASE)
        clock = FrameClock()
        d = VoiceDaemon(load_config(env={}), client=client, wake=FakeWake(), vad=FakeVAD(), stt=FakeSTT(),
                        tts=FakeTTS(), sink=MemorySink(), clock=clock)
        d.rig_clock = clock
        try:
            yield ollama, d, page
        finally:
            ollama.release.set()
            await client.aclose()
            await page.aclose()


async def feed(d, frames):
    for f in frames:
        d.rig_clock.t += 0.08
        await d.process_frame(f)
        await asyncio.sleep(0)


async def ask(d, text):
    d.stt.push(text, 0.99)
    await feed(d, wake_frames() + silence(0.3) + speech(1.0) + silence(1.0))


async def spoken_while_paused(tmp_path, listed):
    async with stack(tmp_path, listed) as (ollama, d, page):
        await d.control("resume", "ui")
        await ask(d, "what is the capital of australia")
        await asyncio.wait_for(ollama.mid.wait(), 10)
        for _ in range(200):                                   # give the first sentence every chance to arrive
            await asyncio.sleep(0.005)
            if d.tts.spoken:
                break
        during = list(d.tts.spoken)
        state_during = d.sm.state
        assert not ollama.finished
        ollama.release.set()
        await d.wait_turn()
        await asyncio.sleep(0)
        view = (await page.get(f"/sessions/{d.session_id}")).json()
        return during, state_during, list(d.tts.spoken), [m["content"] for m in view["messages"]]


async def test_listed_model_first_sentence_is_spoken_while_the_model_is_still_writing(tmp_path):
    during, state, spoken, saved = await spoken_while_paused(tmp_path, (MODEL,))
    assert during == ["The capital of Australia is Canberra."]
    assert state == State.SPEAKING
    assert spoken == ["The capital of Australia is Canberra.", "It is in the Australian Capital Territory."]
    assert saved == ["what is the capital of australia", "".join(CHUNKS)]


async def test_unlisted_model_speaks_nothing_until_the_model_has_finished(tmp_path):
    during, state, spoken, saved = await spoken_while_paused(tmp_path, ())
    assert during == [] and state == State.THINKING
    assert spoken == ["The capital of Australia is Canberra.", "It is in the Australian Capital Territory."]
    assert saved == ["what is the capital of australia", "".join(CHUNKS)]


async def test_the_streaming_transport_really_streams(tmp_path):
    """Guard for the helper itself: the first SSE delta reaches the client while the model is still paused."""
    async with stack(tmp_path, (MODEL,)) as (ollama, d, page):
        sid = (await page.post("/sessions", json={})).json()["session_id"]
        async with page.stream("POST", "/chat/stream", json={"message": "q", "session_id": sid}) as r:
            got = []

            async def read():
                async for chunk in r.aiter_text():
                    got.append((chunk, ollama.release.is_set()))

            task = asyncio.create_task(read())
            await asyncio.wait_for(ollama.mid.wait(), 10)
            for _ in range(200):
                await asyncio.sleep(0.005)
                if any("event: delta" in c for c, _ in got):
                    break
            ollama.release.set()
            await asyncio.wait_for(task, 10)
        first_delta = next((c, released) for c, released in got if "event: delta" in c)
        assert "The capital of Australia is Canberra." in first_delta[0] and first_delta[1] is False


async def test_a_full_stop_at_the_end_of_what_arrived_waits_for_the_next_token(tmp_path):
    """Documents the one-token wait: paused right after "Canberra." nothing is spoken yet, even when listed."""
    ollama_chunks = ["The capital of Australia is Canberra. ", "It is in the ACT."]
    async with stack(tmp_path, (MODEL,)) as (ollama, d, page):
        ollama.chunks = ollama_chunks
        await d.control("resume", "ui")
        await ask(d, "what is the capital of australia")
        await asyncio.wait_for(ollama.mid.wait(), 10)
        for _ in range(50):
            await asyncio.sleep(0.005)
        assert d.tts.spoken == []
        ollama.release.set()
        await d.wait_turn()
        assert d.tts.spoken == ["The capital of Australia is Canberra.", "It is in the ACT."]
