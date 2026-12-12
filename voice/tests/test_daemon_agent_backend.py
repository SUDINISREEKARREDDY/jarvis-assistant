"""Run 5 R2 end to end: daemon → REAL backend (in-process, temp database) → /voice/agent → agent → tool, with a
MOCKED app launcher and a temporary approved folder. Chat turns still stream from a fake Ollama."""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from voice.audio_io import MemorySink
from voice.backend_client import BackendClient
from voice.config import load_config
from voice.daemon import VoiceDaemon
from voice.state import State

from daemon_fakes import FakeSTT, FakeTTS, FakeVAD, FakeWake, FrameClock
from test_daemon_backend import BASE, StreamingOllama, say, settle

from backend.agent import tools_mac  # noqa: E402
from backend.agent.config import AgentConfig  # noqa: E402
from backend.config import Settings  # noqa: E402
from backend.main import create_app  # noqa: E402

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_real_launch(monkeypatch):
    class Forbidden:
        DEVNULL = None

        @staticmethod
        def run(*a, **k):
            raise AssertionError("a real process launch was attempted")
    monkeypatch.setattr(tools_mac, "subprocess", Forbidden)


@asynccontextmanager
async def stack(tmp_path):
    base = os.path.realpath(tmp_path)
    home = os.path.join(base, "home")
    root = os.path.join(home, "JARVIS-Files")
    os.makedirs(root, mode=0o700)
    Path(root, "hello.txt").write_text("Hello from JARVIS.\n")
    launches = []
    ollama = StreamingOllama()
    settings = Settings(db_path=os.path.join(base, "data", "jarvis.db"), voice_enabled=True, fallback_model=None)
    app = create_app(settings, transport=httpx.MockTransport(ollama))
    app.state.agent_overrides = {"launcher": lambda b: launches.append(b) or 0, "home": home,
                                 "config": AgentConfig(approved_roots=(root,))}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        client = BackendClient(BASE, token=app.state.voice.token, transport=transport)
        clock = FrameClock()
        d = VoiceDaemon(load_config(env={}), client=client, wake=FakeWake(), vad=FakeVAD(), stt=FakeSTT(),
                        tts=FakeTTS(), sink=MemorySink(), clock=clock)
        d.rig_clock = clock
        await d.control("resume", "ui")
        try:
            yield app, ollama, d, launches, base
        finally:
            await client.aclose()


async def test_voice_tool_turns_end_to_end(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, launches, base):
        await say(d, "Hey JARVIS, open Safari.")
        await settle(d)
        assert launches == ["com.apple.Safari"] and d.tts.spoken[-1] == "Opening Safari."
        await say(d, "Read hello.txt from the JARVIS-Files folder.", wake=False)        # follow-up window
        await settle(d)
        assert d.tts.spoken[-1] == "Reading hello.txt (3 words)."
        await say(d, "open Terminal", wake=False)
        await settle(d)
        assert launches == ["com.apple.Safari"] and "Terminal" not in d.tts.spoken[-1]
        await say(d, "Open Spotify.", wake=False)                # Run 10: the live finding; the code answers, not the model
        await settle(d)
        assert d.tts.spoken[-1] == "I can only open Safari, Notes, Calendar and Visual Studio Code."
        assert launches == ["com.apple.Safari"]
        assert ollama.requests == [] and d.session_id is None and len(app.state.sessions) == 0
        lines = [json.loads(x) for x in Path(base, "data", "audit", "audit.jsonl").read_text().splitlines()]
        assert [(x["tool"], x["result_code"]) for x in lines] == [
            ("open_application", "ok"), ("read_approved_document", "ok"), ("open_application", "invalid_arguments"),
            ("open_application", "invalid_arguments")]


async def test_ordinary_questions_still_stream_from_the_model(tmp_path):
    async with stack(tmp_path) as (app, ollama, d, launches, base):
        ollama.replies.append(["Two plus two ", "is four."])
        await say(d, "Tell me about two plus two.")
        await settle(d)
        assert d.tts.spoken == ["Two plus two is four."] and len(ollama.requests) == 1
        assert d.session_id is not None and launches == [] and d.sm.state == State.FOLLOW_UP


async def test_the_model_knows_what_the_tools_just_did(tmp_path):
    """Run 10, the second half of the live finding: "you just opened Safari" was answered with "I have no permission"."""
    async with stack(tmp_path) as (app, ollama, d, launches, base):
        await say(d, "Hey JARVIS, open Safari.")
        await settle(d)
        ollama.replies.append(["Yes, Safari is open."])
        await say(d, "You just opened Safari.", wake=False)
        await settle(d)
        assert d.tts.spoken == ["Opening Safari.", "Yes, Safari is open."] and launches == ["com.apple.Safari"]
        (request,) = ollama.requests
        assert "JARVIS's tools did this, oldest first: opened Safari. This is true" in request["messages"][0]["content"]
        assert [m["content"] for m in request["messages"][1:]] == ["You just opened Safari."]
