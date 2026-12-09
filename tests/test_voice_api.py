"""Run 4 M3 (E2): /voice/* — disabled by default, token for daemon routes, origin guard for control,
fixed status schema (no text, ids or audio), offline detection, command queue, SSE, token file rules."""
from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from backend.api.voice import (MAX_PENDING_COMMANDS, VoiceHub, remove_token, status_events, write_token)
from p1_support import db_path_in

pytestmark = pytest.mark.anyio
ORIGIN = "http://127.0.0.1:8001"

STATUS = {"state": "standby", "mic_open": True, "speaking": False, "echo_mode": "headphones",
          "wake_engine": "openwakeword", "wake_threshold": 0.5, "stt_engine": "parakeet", "tts_engine": "kokoro",
          "tts_voice": "af_heart", "seq": 1}


def tok(client):
    return {"X-JARVIS-Voice-Token": client.app.state.voice.token}


async def push(client, body=None, headers=None):
    return await client.post("/voice/status", json=body or STATUS, headers=headers if headers is not None
                             else tok(client))


async def test_disabled_by_default(client):
    r = await client.get("/voice/status")
    assert r.status_code == 200 and r.json() == {"enabled": False, "daemon": "disabled", "heartbeat_age_s": None,
                                                 "status": None}
    assert client.app.state.voice.token is None
    r = await client.post("/voice/status", json=STATUS, headers={"X-JARVIS-Voice-Token": "x"})
    assert r.status_code == 403 and r.json()["code"] == "voice_disabled"
    r = await client.post("/voice/control", json={"action": "stop_listening"})
    assert r.status_code == 409 and r.json()["code"] == "voice_disabled"


async def test_status_round_trip(make_client):
    async with make_client(voice_enabled=True) as client:
        r = await client.get("/voice/status")
        assert r.json()["daemon"] == "offline" and r.json()["status"] is None
        assert (await push(client)).json() == {"ok": True}
        r = (await client.get("/voice/status")).json()
        assert r["daemon"] == "online" and r["status"]["state"] == "standby" and r["status"]["mic_open"] is True
        assert r["heartbeat_age_s"] is not None and r["heartbeat_age_s"] < 1


@pytest.mark.parametrize("headers", [{}, {"X-JARVIS-Voice-Token": "wrong"}, {"X-JARVIS-Voice-Token": ""}])
async def test_daemon_routes_need_the_token(make_client, headers, jarvis_logs):
    async with make_client(voice_enabled=True) as client:
        for path, body in (("/voice/status", STATUS), ("/voice/commands", {"wait_s": 0})):
            r = await client.post(path, json=body, headers=headers)
            assert r.status_code == 401 and r.json()["code"] == "voice_unauthorized"
        assert client.app.state.voice.token not in jarvis_logs.text
        assert (await client.get("/voice/status")).json()["daemon"] == "offline"


async def test_duplicate_token_headers_refused(make_client):
    async with make_client(voice_enabled=True) as client:
        t = client.app.state.voice.token
        r = await client.post("/voice/status", json=STATUS,
                              headers=[("X-JARVIS-Voice-Token", t), ("X-JARVIS-Voice-Token", t)])
        assert r.status_code == 401


@pytest.mark.parametrize("change", [
    {"transcript": "hello"}, {"session_id": "a" * 32}, {"audio": [1, 2]}, {"state": "dancing"},
    {"tts_voice": "af heart!"}, {"error": "Error: /Users/x"}, {"wake_threshold": 2}, {"mic_open": "yes"},
    {"seq": -1}, {"tool_tier": 5}, {"tool_name": "Open Calculator"},
])
async def test_status_schema_is_fixed(make_client, change):
    async with make_client(voice_enabled=True) as client:
        r = await push(client, {**STATUS, **change})
        assert r.status_code == 422 and r.json()["code"] == "invalid_request"
        assert (await client.get("/voice/status")).json()["status"] is None


async def test_status_size_cap(make_client):
    async with make_client(voice_enabled=True) as client:
        body = json.dumps({**STATUS, "pad": "x" * 1100}).encode()
        r = await client.post("/voice/status", content=body,
                              headers={**tok(client), "content-type": "application/json"})
        assert r.status_code == 413


async def test_offline_after_missing_heartbeats(make_client):
    async with make_client(voice_enabled=True) as client:
        hub = client.app.state.voice
        now = [1000.0]
        hub.clock = lambda: now[0]
        await push(client)
        assert (await client.get("/voice/status")).json()["daemon"] == "online"
        now[0] += 5.1
        r = (await client.get("/voice/status")).json()
        assert r["daemon"] == "offline" and r["status"] is None           # stale state is never shown


async def test_control_queue_and_stop_first(make_client):
    async with make_client(voice_enabled=True) as client:
        r = await client.post("/voice/control", json={"action": "stop_speaking"})
        assert r.status_code == 409 and r.json()["code"] == "voice_offline"
        await push(client)
        for a in ("stop_speaking", "end_conversation", "stop_listening"):
            r = await client.post("/voice/control", json={"action": a}, headers={"Origin": ORIGIN})
            assert r.status_code == 200 and r.json() == {"queued": True, "action": a}
        r = await client.post("/voice/commands", json={"wait_s": 0}, headers=tok(client))
        assert r.json() == {"commands": ["stop_listening", "stop_speaking", "end_conversation"]}
        r = await client.post("/voice/commands", json={"wait_s": 0}, headers=tok(client))
        assert r.json() == {"commands": []}


async def test_control_queue_bound_never_blocks_stop(make_client):
    async with make_client(voice_enabled=True) as client:
        await push(client)
        for _ in range(MAX_PENDING_COMMANDS):
            assert (await client.post("/voice/control", json={"action": "stop_speaking"})).status_code == 200
        r = await client.post("/voice/control", json={"action": "resume"})
        assert r.status_code == 429 and r.json()["code"] == "voice_busy"
        assert (await client.post("/voice/control", json={"action": "stop_listening"})).status_code == 200


@pytest.mark.parametrize("body", [{"action": "start_recording"}, {"action": "stop_listening", "x": 1}, {},
                                  {"action": 1}])
async def test_control_rejects_unknown(make_client, body):
    async with make_client(voice_enabled=True) as client:
        await push(client)
        r = await client.post("/voice/control", json=body)
        assert r.status_code == 422


async def test_control_form_post_refused(make_client):
    async with make_client(voice_enabled=True) as client:
        await push(client)
        r = await client.post("/voice/control", content=b"action=stop_listening",
                              headers={"content-type": "application/x-www-form-urlencoded"})
        assert r.status_code == 422


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "null"},
                                     {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://127.0.0.1:5173"}])
async def test_origin_guard_on_voice_posts(make_client, headers):
    async with make_client(voice_enabled=True) as client:
        await push(client)
        for path, body, extra in (("/voice/control", {"action": "stop_listening"}, {}),
                                  ("/voice/status", STATUS, tok(client)),
                                  ("/voice/commands", {"wait_s": 0}, tok(client))):
            r = await client.post(path, json=body, headers={**headers, **extra})
            assert r.status_code == 403 and r.json()["code"] == "forbidden_origin"
        assert client.app.state.voice.commands == type(client.app.state.voice.commands)()


async def test_long_poll_returns_when_a_command_arrives(make_client):
    async with make_client(voice_enabled=True) as client:
        await push(client)
        poll = asyncio.create_task(client.post("/voice/commands", json={"wait_s": 5}, headers=tok(client)))
        await asyncio.sleep(0.05)
        assert not poll.done()
        await client.post("/voice/control", json={"action": "stop_listening"})
        r = await asyncio.wait_for(poll, 2)
        assert r.json() == {"commands": ["stop_listening"]}


async def test_long_poll_wait_is_capped(make_client):
    async with make_client(voice_enabled=True) as client:
        r = await client.post("/voice/commands", json={"wait_s": 60}, headers=tok(client))
        assert r.status_code == 422


async def test_logs_hold_no_token_or_text(make_client, jarvis_logs):
    async with make_client(voice_enabled=True) as client:
        await push(client)
        await client.post("/voice/control", json={"action": "stop_listening"})
        await client.post("/voice/status", json=STATUS, headers={"X-JARVIS-Voice-Token": "guess-123"})
        text = jarvis_logs.text
        assert client.app.state.voice.token not in text and "guess-123" not in text
        assert "voice state=standby" in text and "voice control action=stop_listening" in text


async def test_sse_sends_on_change_and_offline():
    now = [0.0]
    hub = VoiceHub(enabled=True, offline_after_s=5.0, clock=lambda: now[0])
    gen = status_events(hub, keepalive_s=15.0, recheck_s=0.01)
    first = await gen.__anext__()
    assert first.startswith(b"event: status\n") and b'"daemon":"offline"' in first
    hub.last_seen, hub.status = now[0], dict(STATUS)
    await hub.notify()
    second = await asyncio.wait_for(gen.__anext__(), 1)
    assert b'"daemon":"online"' in second and b'"state":"standby"' in second
    now[0] += 6                                                    # heartbeats stopped
    third = await asyncio.wait_for(gen.__anext__(), 1)
    assert b'"daemon":"offline"' in third and b'"status":null' in third
    now[0] += 16
    assert await asyncio.wait_for(gen.__anext__(), 1) == b": keep-alive\n\n"
    await hub.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(gen.__anext__(), 1)


async def test_events_route_content_type(make_client):
    async with make_client(voice_enabled=True) as client:
        hub = client.app.state.voice
        task = asyncio.create_task(client.get("/voice/events"))
        await asyncio.sleep(0.05)
        await hub.close()                                          # ends the stream so the body completes
        r = await asyncio.wait_for(task, 3)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        assert r.text.startswith("event: status\n")


# ------------------------------------------------------------------ token file
async def test_token_file_written_0600_and_removed(make_client, tmp_path):
    db = db_path_in(tmp_path)
    async with make_client(voice_enabled=True, db_path=db) as client:
        path = os.path.join(os.path.dirname(db), "voice.token")
        st = os.lstat(path)
        assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
        with open(path) as f:
            assert f.read() == client.app.state.voice.token
        assert (await push(client)).status_code == 200
    assert not os.path.exists(path)


async def test_no_token_file_when_disabled(make_client, tmp_path):
    db = db_path_in(tmp_path)
    async with make_client(db_path=db):
        assert not os.path.exists(os.path.join(os.path.dirname(db), "voice.token"))


async def test_token_is_new_every_boot(make_client):
    async with make_client(voice_enabled=True) as c1:
        t1 = c1.app.state.voice.token
    async with make_client(voice_enabled=True) as c2:
        assert c2.app.state.voice.token != t1 and len(t1) >= 40


def test_write_token_replaces_a_symlink_without_following(tmp_path):
    target = tmp_path / "victim.txt"
    target.write_text("keep me")
    link = tmp_path / "voice.token"
    link.symlink_to(target)
    write_token(str(link), "TOKEN")
    assert target.read_text() == "keep me"
    assert not link.is_symlink() and link.read_text() == "TOKEN"
    assert stat.S_IMODE(os.lstat(link).st_mode) == 0o600


def test_remove_token_leaves_a_foreign_file(tmp_path):
    p = tmp_path / "voice.token"
    p.write_text("someone else's")
    remove_token(str(p), "TOKEN")
    assert p.exists()
    write_token(str(p), "TOKEN")
    remove_token(str(p), "TOKEN")
    assert not p.exists()


async def test_unwritable_token_folder_refuses_daemon_routes(make_client, tmp_path):
    missing = str(tmp_path / "nope" / "voice.token")
    async with make_client(voice_enabled=True, voice_token_file=missing) as client:
        assert client.app.state.voice.token is None
        r = await client.post("/voice/status", json=STATUS, headers={"X-JARVIS-Voice-Token": "x"})
        assert r.status_code == 503 and r.json()["code"] == "voice_unavailable"


def test_settings_from_env():
    from backend.config import ConfigError, load_settings
    s = load_settings({"JARVIS_VOICE_ENABLED": "true", "JARVIS_VOICE_TOKEN_FILE": "/tmp/x/voice.token"})
    assert s.voice_enabled and s.voice_token_path == "/tmp/x/voice.token"
    assert load_settings({}).voice_enabled is False
    for env in ({"JARVIS_VOICE_TOKEN_FILE": "voice.token"}, {"JARVIS_VOICE_TOKEN_FILE": "/tmp/../x.token"},
                {"JARVIS_VOICE_TOKEN_FILE": "/tmp/x.txt"}, {"JARVIS_VOICE_ENABLED": "maybe"},
                {"JARVIS_VOICE_OFFLINE_AFTER_S": "1"}):
        with pytest.raises(ConfigError):
            load_settings(env)
