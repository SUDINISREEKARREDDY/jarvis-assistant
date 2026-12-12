"""Run 10 X2: in voice mode the model is told what the tools can do (from the live configuration) and what they just did.
Nothing of it is saved, logged or shown, and the default text prompt stays byte-identical."""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from backend.agent import tools_mac
from backend.agent.capabilities import MAX_NOTES, NOTE_TTL_S, ActionNotes, capability_text
from backend.agent.config import AgentConfig
from backend.config import Settings
from backend.context import VOICE_STYLE, build_system, fixed_estimate, plan_first
from backend.main import create_app
from backend.ollama_service import SYSTEM_PROMPT
from p1_support import decide, end, new_session, say
from stream_support import stream_reply, stream_turn

pytestmark = pytest.mark.anyio
ALL = ("get_time", "get_date", "calculate", "convert_units", "open_application", "search_approved_folder", "read_approved_document")


@pytest.fixture(autouse=True)
def no_real_launch(monkeypatch):
    class Forbidden:
        DEVNULL = None

        @staticmethod
        def run(*a, **k):
            raise AssertionError("a real process launch was attempted")
    monkeypatch.setattr(tools_mac, "subprocess", Forbidden)


@asynccontextmanager
async def voice_client(fake_ollama, tmp_path, config=None, launch_code=0, **settings):
    base = os.path.realpath(tmp_path)
    home = os.path.join(base, "home")
    root = os.path.join(home, "JARVIS-Files")
    os.makedirs(root, exist_ok=True)
    Path(root, "hello.txt").write_text("PELICAN text")
    app = create_app(Settings(db_path=os.path.join(base, "data", "jarvis.db"), voice_enabled=True, **settings),
                     transport=httpx.MockTransport(fake_ollama))
    app.state.agent_overrides = {"launcher": lambda b: launch_code, "home": home,
                                 "config": config or AgentConfig(approved_roots=(root,))}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001") as c:
            c.app = app
            yield c


async def agent(c, text):
    r = await c.post("/voice/agent", json={"text": text}, headers={"X-JARVIS-Voice-Token": c.app.state.voice.token})
    assert r.status_code == 200, r.text
    return r.json()


async def voice_session(c):
    return (await c.post("/sessions", json={"mode": "voice"})).json()["session_id"]


def system(fake_ollama):
    return fake_ollama.calls[-1]["messages"][0]["content"]


# ------------------------------------------------------------------ the text
def test_the_full_capability_text():
    t = capability_text(ALL, ("Safari", "Notes"), ("JARVIS-Files",))
    assert t.startswith("\n\nBy voice, JARVIS's built-in tools can do this: tell the date and time; do sums; convert units; "
                        "open these apps and no others: Safari, Notes; search for files and read text files in the approved "
                        "folder JARVIS-Files. ")
    for rule in ("Never say that you opened, changed, sent or looked up anything", "never deny an ability in this list",
                 "never claim one that is not in it", "say briefly that you can't do that and name what JARVIS can do"):
        assert rule in t
    assert len(t) < 900


@pytest.mark.parametrize("enabled,apps,folders,listed", [
    (("get_time",), ("Safari",), ("F",), "tell the date and time"),
    (("get_datetime",), (), (), "tell the date and time"),
    (("calculate", "convert_units"), (), (), "do sums; convert units"),
    (("open_application",), (), ("F",), "nothing besides conversation"),
    (("search_approved_folder", "read_approved_document"), ("Safari",), (), "nothing besides conversation"),
    (("read_approved_document",), (), ("A", "B"), "read text files in the approved folders A, B"),
    ((), ("Safari",), ("F",), "nothing besides conversation"),
])
def test_only_what_is_really_available_is_listed(enabled, apps, folders, listed):
    assert f"can do this: {listed}. The tools act" in capability_text(enabled, apps, folders)


def test_the_prompt_builder_adds_the_text_only_in_voice_mode_and_counts_it():
    assert build_system([], (), voice_extra="EXTRA") == SYSTEM_PROMPT
    assert plan_first([], [], "hi", voice_extra="EXTRA") == plan_first([], [], "hi")
    p = plan_first([], [], "hi", voice=True, voice_extra="EXTRA")
    assert p.system == SYSTEM_PROMPT + VOICE_STYLE + "EXTRA" and p.fixed_est == fixed_estimate(p.system, "hi")


# ------------------------------------------------------------------ the notes
def test_notes_are_fixed_words_bounded_and_forgotten():
    now = [0.0]
    n = ActionNotes(lambda: now[0])
    assert n.text() == ""
    for tool, code in (("calculate", "ok"), ("get_time", "ok"), ("search_approved_folder", "no_approved_roots"),
                       ("read_approved_document", "not_found"), ("", "ok")):
        n.add(tool, code)
    assert n.text() == ""                                          # nothing that could be mistaken for an action
    n.add("open_application", "invalid_arguments")
    n.add("open_application", "ok", "Safari")
    assert "oldest first: refused to open an app that is not in the list; opened Safari. This is true" in n.text()
    now[0] = 10.0
    for _ in range(MAX_NOTES):
        n.add("open_application", "launch_failed", "Notes")
    assert n.text().count("did not work") == MAX_NOTES and "opened" not in n.text()
    now[0] = 10.0 + NOTE_TTL_S
    assert n.text() == ""


# ------------------------------------------------------------------ through the API
async def test_voice_turns_carry_the_configured_abilities_and_default_turns_do_not(fake_ollama, tmp_path):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    async with voice_client(fake_ollama, tmp_path) as c:
        text = capability_text(ALL, ("Safari", "Notes", "Calendar", "Visual Studio Code"), ("JARVIS-Files",))
        sid = await voice_session(c)
        await say(c, sid, "how are you?")
        assert system(fake_ollama) == SYSTEM_PROMPT + VOICE_STYLE + text
        fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply("Still fine.")
        await stream_turn(c, sid, "and now?")
        assert system(fake_ollama) == SYSTEM_PROMPT + VOICE_STYLE + text
        fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
        await agent(c, "open Safari")
        await say(c, await new_session(c), "how are you?")          # a text session
        assert system(fake_ollama) == SYSTEM_PROMPT
        await c.post("/chat", json={"message": "hi"})                # a one-shot turn
        assert system(fake_ollama) == SYSTEM_PROMPT


async def test_the_text_follows_the_configuration(fake_ollama, tmp_path):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    cfg = AgentConfig(enabled_tools=("get_time", "open_application"), apps=("Notes",))
    async with voice_client(fake_ollama, tmp_path, config=cfg) as c:
        await say(c, await voice_session(c), "hello")
        s = system(fake_ollama)
        assert "can do this: tell the date and time; open these apps and no others: Notes. The tools" in s
        assert "Safari" not in s and "folder" not in s


async def test_the_model_learns_what_the_tools_did_and_nothing_is_saved(fake_ollama, tmp_path, caplog):
    caplog.set_level("DEBUG")
    fake_ollama.chat_behaviour["qwen3:4b"] = "Yes, it is open."
    async with voice_client(fake_ollama, tmp_path) as c:
        assert (await agent(c, "open Safari"))["code"] == "ok"
        assert (await agent(c, "open Spotify"))["code"] == "invalid_arguments"
        await agent(c, "Read hello.txt from the JARVIS-Files folder")
        sid = await voice_session(c)
        await say(c, sid, "you just opened a browser")
        s = system(fake_ollama)
        assert s.endswith("oldest first: opened Safari; refused to open an app that is not in the list; found the document the user "
                          "asked for. This is true; if the user mentions it, confirm it.")
        for private in ("Spotify", "hello.txt", "PELICAN"):
            assert private not in s
        assert [m["content"] for m in fake_ollama.calls[-1]["messages"][1:]] == ["you just opened a browser"]
        view = json.dumps((await c.get(f"/sessions/{sid}")).json())
        await end(c, sid)
        cid = (await decide(c, sid, True)).json()["conversation_id"]
        saved = json.dumps((await c.get(f"/conversations/{cid}/messages")).json())
        for place in (view, saved, caplog.text):
            assert "opened Safari" not in place and "built-in tools" not in place
        assert "you just opened a browser" in saved


async def test_a_failed_launch_is_never_reported_as_opened(fake_ollama, tmp_path):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    async with voice_client(fake_ollama, tmp_path, launch_code=1) as c:
        assert (await agent(c, "open Safari"))["code"] == "launch_failed"
        await say(c, await voice_session(c), "did it work?")
        s = system(fake_ollama)
        assert "tried to open an app, but it did not work" in s and "opened Safari" not in s


async def test_the_agent_route_still_takes_no_session_id(fake_ollama, tmp_path):
    async with voice_client(fake_ollama, tmp_path) as c:
        r = await c.post("/voice/agent", json={"text": "open Safari", "session_id": "0" * 32},
                         headers={"X-JARVIS-Voice-Token": c.app.state.voice.token})
        assert r.status_code == 422
        assert c.app.state.voice_notes.text() == ""


async def test_without_an_agent_the_model_is_told_there_are_no_abilities(fake_ollama, tmp_path):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Fine."
    async with voice_client(fake_ollama, tmp_path, config=AgentConfig(apps=("Terminal",))) as c:
        assert c.app.state.voice_agent is None
        await say(c, await voice_session(c), "open Safari")
        assert "can do this: nothing besides conversation." in system(fake_ollama)
