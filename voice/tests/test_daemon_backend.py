"""M3 end to end: the daemon against the REAL JARVIS backend (in-process ASGI, no port, temporary database)
whose Ollama is a fake streaming server (httpx.MockTransport). Needs voice/requirements-voice-test.txt.

Checks the whole contract: session creation, /chat/stream parsing, transcript, end → spoken question →
allowlisted yes → saved conversation; silence → nothing saved; barge-in → /sessions/{id}/cancel → the
interrupted turn is not kept; status pushes with the token pass the backend's fixed schema; a UI Stop
through /voice/control reaches the daemon through the command long-poll.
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
from voice.daemon import SPOKEN, VoiceDaemon
from voice.state import State

from daemon_fakes import FakeSTT, FakeTTS, FakeVAD, FakeWake, FrameClock, silence, speech, wake_frames

# Needs voice/requirements-voice-test.txt in voice-env: a missing install FAILS here (never a silent skip).
from backend.api.voice import VoiceStatusIn  # noqa: E402
from backend.config import Settings  # noqa: E402
from backend.main import create_app  # noqa: E402

pytestmark = pytest.mark.anyio
BASE = "http://127.0.0.1:8001"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class StreamingOllama:
    """Fake Ollama /api/chat with stream:true. ``replies`` are lists of chunks; ``gate`` (if set) holds the
    stream after the first chunk until released or the client goes away."""

    def __init__(self) -> None:
        self.replies = []
        self.gate = None
        self.mid = None
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
        payload = json.loads(request.content)
        self.requests.append(payload)
        chunks = self.replies.pop(0) if self.replies else ["OK."]
        gate, mid = self.gate, self.mid

        async def body():
            for i, c in enumerate(chunks):
                yield (json.dumps({"message": {"role": "assistant", "content": c}, "done": False}) + "\n").encode()
                if i == 0 and gate is not None:
                    mid.set()
                    await gate.wait()
            yield (json.dumps({"message": {"content": ""}, "done": True, "done_reason": "stop",
                               "prompt_eval_count": 10, "eval_count": 5}) + "\n").encode()

        return httpx.Response(200, content=body())


@asynccontextmanager
async def stack(tmp_path):
    ollama = StreamingOllama()
    db = os.path.join(os.path.realpath(tmp_path), "data", "jarvis.db")
    settings = Settings(db_path=db, voice_enabled=True, fallback_model=None)
    app = create_app(settings, transport=httpx.MockTransport(ollama))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        client = BackendClient(BASE, token=app.state.voice.token, transport=transport)
        page = httpx.AsyncClient(transport=transport, base_url=BASE)
        cfg = load_config(env={})
        clock = FrameClock()
        d = VoiceDaemon(cfg, client=client, wake=FakeWake(), vad=FakeVAD(), stt=FakeSTT(), tts=FakeTTS(),
                        sink=MemorySink(), clock=clock)
        d.rig_clock = clock
        try:
            yield app, ollama, d, page
        finally:
            await client.aclose()
            await page.aclose()


async def feed(d, frames):
    for f in frames:
        d.rig_clock.t += 0.08
        await d.process_frame(f)
        await asyncio.sleep(0)


async def say(d, text, conf=0.99, wake=True):
    d.stt.push(text, conf)
    if wake:
        await feed(d, wake_frames() + silence(0.3))
    await feed(d, speech(1.0) + silence(1.0))


async def settle(d):
    await d.wait_turn()
    await asyncio.sleep(0)


async def conversations(page):
    return (await page.get("/conversations")).json()["items"]


async def test_conversation_saved_after_spoken_yes(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        ollama.replies = [["Four", ", obviously."], ["Six."]]
        await say(d, "tell me about two plus two")
        await settle(d)
        await say(d, "and three plus three", wake=False)
        await settle(d)
        assert d.tts.spoken == ["Four, obviously.", "Six."]
        sid = d.session_id
        view = (await page.get(f"/sessions/{sid}")).json()
        assert [m["content"] for m in view["messages"]] == ["tell me about two plus two", "Four, obviously.",
                                                            "and three plus three", "Six."]
        assert ollama.requests[0]["stream"] is True
        # Run 7: the daemon's session is in voice mode: the speakable style line ends the system prompt
        from backend.context import VOICE_STYLE
        from backend.ollama_service import SYSTEM_PROMPT
        # Run 10: followed by what the tools can do
        expected = SYSTEM_PROMPT + VOICE_STYLE + app.state.voice_agent.capabilities
        assert [r["messages"][0]["content"] for r in ollama.requests] == [expected] * 2
        assert [m["content"] for m in ollama.requests[1]["messages"][1:]] == [
            "tell me about two plus two", "Four, obviously.", "and three plus three"]
        await say(d, "goodbye JARVIS", wake=False)
        await settle(d)
        assert d.sm.state == State.AWAITING_CONFIRMATION
        assert d.tts.spoken[-1] == "Would you like to save this conversation?"
        d.stt.push("yes, save it", 0.98)
        await feed(d, speech(0.6) + silence(1.0))
        await settle(d)
        assert d.tts.spoken[-1] == SPOKEN["saved"]
        items = await conversations(page)
        assert len(items) == 1
        msgs = (await page.get(f"/conversations/{items[0]['id']}/messages")).json()["items"]
        assert len(msgs) == 4


async def test_silence_after_the_question_saves_nothing(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        ollama.replies = [["Hello."]]
        await say(d, "hi")
        await settle(d)
        sid = d.session_id
        await say(d, "end conversation", wake=False)
        await settle(d)
        await feed(d, silence(10.5))
        await settle(d)
        assert await conversations(page) == []
        assert (await page.get(f"/sessions/{sid}")).status_code == 404       # decided No: erased


async def test_barge_in_cancels_and_the_turn_is_not_kept(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        ollama.replies = [["Kept."], ["Interrupted ", "answer."]]
        await say(d, "first")
        await settle(d)
        ollama.gate, ollama.mid = asyncio.Event(), asyncio.Event()
        await say(d, "second", wake=False)
        await ollama.mid.wait()
        assert d.sm.state == State.THINKING            # the in-process transport delivers the body at the end
        await d.control("stop_speaking", "ui")
        await settle(d)
        assert d.sm.state == State.STANDBY
        view = (await page.get(f"/sessions/{d.session_id}")).json()
        assert view["turns"] == 1 and [m["content"] for m in view["messages"]] == ["first", "Kept."]
        assert app.state.session_locks.held(d.session_id) is None
        ollama.gate.set()
        ollama.gate = None
        ollama.replies = [["Third works."]]
        await say(d, "third")
        await settle(d)
        assert d.tts.spoken[-1] == "Third works."


async def test_status_and_ui_stop_through_the_backend(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        VoiceStatusIn.model_validate(d.status())                 # the daemon's status fits the schema
        d._running = True
        loops = [asyncio.ensure_future(d.status_loop(interval_s=0.05)),
                 asyncio.ensure_future(d.control_loop(wait_s=0.5))]
        try:
            for _ in range(100):
                pub = (await page.get("/voice/status")).json()
                if pub["daemon"] == "online":
                    break
                await asyncio.sleep(0.02)
            assert pub["status"]["state"] == "standby" and pub["status"]["mic_open"] is True
            r = await page.post("/voice/control", json={"action": "stop_listening"}, headers={"Origin": BASE})
            assert r.status_code == 200
            for _ in range(100):
                if d.sm.state == State.MUTED:
                    break
                await asyncio.sleep(0.02)
            assert d.sm.state == State.MUTED and d.input_open is False
            for _ in range(100):
                pub = (await page.get("/voice/status")).json()
                if pub["status"] and pub["status"]["state"] == "muted":
                    break
                await asyncio.sleep(0.02)
            assert pub["status"]["mic_open"] is False
        finally:
            d._running = False
            d._changed.set()
            await asyncio.gather(*loops, return_exceptions=True)


async def test_wrong_token_is_refused(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        bad = BackendClient(BASE, token="not-the-token", transport=httpx.ASGITransport(app=app))
        from voice.backend_client import BackendError
        with pytest.raises(BackendError) as ei:
            await bad.push_status(d.status())
        assert ei.value.status == 401 and ei.value.code == "voice_unauthorized"
        await bad.aclose()


async def test_backend_busy_is_spoken_generically(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, page):
        await d.control("resume", "ui")
        sid = (await page.post("/sessions", json={})).json()["session_id"]
        d.session_id = sid
        assert app.state.session_locks.try_acquire(sid, "turn")            # another turn holds the session
        await say(d, "hello")
        await settle(d)
        assert d.sm.state == State.ERROR and d.tts.spoken[-1] == SPOKEN["busy"]
        app.state.session_locks.release(sid, "turn")


def test_requirements_test_file_matches_the_backend_lock():
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    lock = {l.split("==")[0].lower(): l.split("==")[1].strip()
            for l in (repo / "requirements.lock").read_text().splitlines() if "==" in l}
    extra = [l for l in (repo / "voice" / "requirements-voice-test.txt").read_text().splitlines() if "==" in l]
    for line in extra:
        name, ver = line.split(" ")[0].split("==")
        assert lock.get(name.lower()) == ver, name
