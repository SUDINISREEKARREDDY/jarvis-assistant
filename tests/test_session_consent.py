"""S10: consent is enforced by the backend. Nothing is written before an explicit yes.

Crash, restart, idle expiry and shutdown discard the transcript; a failed save is
never reported as a success and leaves the session ended.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import backend.chat_service as chat_service
from backend.errors import CATALOGUE
from backend.storage.repositories import save_session as real_save_session
from p1_support import (FakeClock, db_digest, db_path_in, db_rows, decide, end, new_session, raw_bytes,
                        saved_conversation, say)

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parent.parent
EMPTY = {"conversations": [], "messages": [], "memories": []}
MARKER = "unsaved-marker-5be1c0"


async def test_database_untouched_until_yes(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        digest, raw = await db_digest(c), raw_bytes(path)
        sid = await new_session(c)
        for i in range(3):
            await say(c, sid, f"{MARKER} {i}")
        await c.get(f"/sessions/{sid}")
        await end(c, sid)
        await end(c, sid)
        for bad in ({}, {"save": "yes"}, {"save": 1}, {"save": None}):
            assert (await c.post(f"/sessions/{sid}/decision", json=bad)).status_code == 422
        other = await new_session(c)
        await say(c, other, MARKER)
        await end(c, other)
        assert (await decide(c, other, False)).json() == {"saved": False, "discarded": True}
        assert await db_digest(c) == digest
        assert raw_bytes(path) == raw                         # not a single byte written
        assert MARKER.encode() not in raw_bytes(path)
        r = await decide(c, sid, True)
        assert r.status_code == 200 and r.json()["saved"] is True
        assert await db_digest(c) != digest
        rows = await db_rows(c)
        assert len(rows["messages"]) == 6


async def test_p0_style_chat_writes_nothing(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        raw = raw_bytes(path)
        for _ in range(3):
            assert (await c.post("/chat", json={"message": MARKER})).status_code == 200
        assert raw_bytes(path) == raw
        assert len(c.app.state.sessions) == 0
        assert await db_rows(c) == EMPTY


async def test_restart_discards_unsaved_sessions(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        sid = await new_session(c)
        await say(c, sid, MARKER)
        ended = await new_session(c)
        await say(c, ended, MARKER)
        await end(c, ended)
    async with make_client(db_path=path) as c:
        for s in (sid, ended):
            assert (await c.get(f"/sessions/{s}")).status_code == 404
        assert await db_rows(c) == EMPTY
    assert MARKER.encode() not in raw_bytes(path)


async def test_idle_expiry_discards(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path, session_idle_seconds=60) as c:
        clock = FakeClock()
        c.app.state.clock = clock
        sid = await new_session(c)
        await say(c, sid, MARKER)
        await end(c, sid)
        clock.advance(60)
        assert (await decide(c, sid, True)).status_code == 404
        assert await db_rows(c) == EMPTY
    assert MARKER.encode() not in raw_bytes(path)


_CRASH = r"""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
import httpx
from backend.config import Settings
from backend.main import create_app

def ollama(request):
    if request.url.path == "/api/chat":
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "crash reply"}})
    return httpx.Response(404)

async def main():
    app = create_app(Settings(db_path=sys.argv[2]), transport=httpx.MockTransport(ollama))
    ctx = app.router.lifespan_context(app)      # keep a reference: GC would run the shutdown
    await ctx.__aenter__()
    t = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=t, base_url="http://127.0.0.1:8001") as c:
        sid = (await c.post("/sessions", json={})).json()["session_id"]
        assert (await c.post("/chat", json={"message": sys.argv[4], "session_id": sid})).status_code == 200
        if sys.argv[3] in ("ended", "yes"):
            assert (await c.post(f"/sessions/{sid}/end")).status_code == 200
        if sys.argv[3] == "yes":
            r = await c.post(f"/sessions/{sid}/decision", json={"save": True})
            assert r.json()["saved"] is True
    assert len(app.state.sessions) == (0 if sys.argv[3] == "yes" else 1)
    print("READY", flush=True)
    os._exit(0)          # no shutdown, no close: a crash

asyncio.run(main())
"""


def _crash(path, mode):
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    done = subprocess.run([sys.executable, "-I", "-c", _CRASH, str(ROOT), path, mode, MARKER],
                          capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0 and "READY" in done.stdout, done.stderr[-2000:]


@pytest.mark.parametrize("mode", ["active", "ended"])
async def test_crash_before_decision_persists_nothing(make_client, tmp_path, mode):
    path = db_path_in(tmp_path)
    _crash(path, mode)
    assert MARKER.encode() not in raw_bytes(path)
    async with make_client(db_path=path) as c:
        assert await db_rows(c) == EMPTY


async def test_crash_after_yes_keeps_the_committed_save(make_client, tmp_path):
    path = db_path_in(tmp_path)
    _crash(path, "yes")
    async with make_client(db_path=path) as c:
        rows = await db_rows(c)
        assert len(rows["conversations"]) == 1
        assert [m[3] for m in rows["messages"]] == [MARKER, "crash reply"]
        ok = await c.app.state.db.run(lambda conn: conn.execute("PRAGMA integrity_check").fetchall())
        assert ok == [("ok",)]


# ------------------------------------------------------------------ failed saves
class _FailingCommit:
    """Connection proxy: everything works except COMMIT (e.g. disk I/O error)."""

    def __init__(self, conn, exc):
        self._conn, self._exc = conn, exc

    def execute(self, sql, *args):
        if sql == "COMMIT":
            raise self._exc
        return self._conn.execute(sql, *args)


@pytest.mark.parametrize("exc,status,code", [
    (sqlite3.OperationalError("disk I/O error"), 503, "storage_unavailable"),
    (sqlite3.DatabaseError("database disk image is malformed"), 503, "storage_unavailable"),
    (sqlite3.IntegrityError("constraint"), 500, "internal_error"),
])
async def test_failed_commit_is_never_reported_as_success(make_client, tmp_path, monkeypatch,
                                                          exc, status, code):
    path = db_path_in(tmp_path)
    monkeypatch.setattr(chat_service, "save_session",
                        lambda c, *a: real_save_session(_FailingCommit(c, exc), *a))
    async with make_client(db_path=path) as c:
        sid = await new_session(c)
        await say(c, sid, MARKER)
        await end(c, sid)
        r = await decide(c, sid, True)
        assert r.status_code == status
        assert r.json()["code"] == code and r.json()["detail"] == CATALOGUE[code][1]
        assert "saved" not in r.json()
        assert "disk" not in r.text and "malformed" not in r.text and "constraint" not in r.text
        assert await db_rows(c) == EMPTY                      # rolled back
        view = (await c.get(f"/sessions/{sid}")).json()
        assert view["state"] == "ended" and view["turns"] == 1  # kept: the user can retry or say no
        assert c.app.state.session_locks.held(sid) is None
        monkeypatch.setattr(chat_service, "save_session", real_save_session)
        r = await decide(c, sid, True)                       # retry succeeds
        assert r.status_code == 200 and r.json()["saved"] is True
        assert len((await db_rows(c))["messages"]) == 2


async def test_failed_save_then_no_discards(make_client, tmp_path, monkeypatch):
    def boom(c, *a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(chat_service, "save_session", boom)
    async with make_client(db_path=db_path_in(tmp_path)) as c:
        sid = await new_session(c)
        await say(c, sid)
        await end(c, sid)
        assert (await decide(c, sid, True)).status_code == 503
        assert (await decide(c, sid, False)).json() == {"saved": False, "discarded": True}
        assert await db_rows(c) == EMPTY


async def test_save_while_storage_closing_is_503(make_client, tmp_path):
    async with make_client(db_path=db_path_in(tmp_path)) as c:
        sid = await new_session(c)
        await say(c, sid)
        await end(c, sid)
        c.app.state.db._closing = True               # what close() sets first
        try:
            r = await decide(c, sid, True)
        finally:
            c.app.state.db._closing = False
        assert r.status_code == 503 and r.json()["code"] == "storage_unavailable"
        assert (await c.get(f"/sessions/{sid}")).json()["state"] == "ended"


async def test_rescan_at_save_refuses_unredacted_text(make_client, tmp_path):
    """Defence in depth: if a transcript somehow held an unredacted secret, save_session's
    re-scan refuses it: 500, nothing written, session kept."""
    from backend.secret_scanner import RedactedText
    async with make_client(db_path=db_path_in(tmp_path), raise_app_exceptions=False) as c:
        sid = await new_session(c)
        await say(c, sid)
        await end(c, sid)
        s = c.app.state.sessions.get(sid)
        bad = s.turns[0].__class__(**{**s.turns[0].__dict__,
                                      "user": RedactedText("token ghp_" + "a" * 36)})
        s.turns[0] = bad
        r = await decide(c, sid, True)
        assert r.status_code == 500 and r.json()["code"] == "internal_error"
        assert await db_rows(c) == EMPTY
        assert (await c.get(f"/sessions/{sid}")).json()["state"] == "ended"


# ------------------------------------------------------------------ conversation_changed (D6)
def _append_outside(conn, cid):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                 "VALUES (?, 'user', 'outside', 9999999999999)", (cid,))
    conn.execute("INSERT INTO messages (conversation_id, role, content, created_at, model) "
                 "VALUES (?, 'assistant', 'outside', 9999999999999, 'm')", (cid,))
    conn.execute("COMMIT")


def _delete_outside(conn, cid):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DELETE FROM conversations WHERE id = ?", (cid,))
    conn.execute("COMMIT")


@pytest.mark.parametrize("change", [_append_outside, _delete_outside])
async def test_resumed_conversation_changed_outside_is_409(client, change):
    cid = await saved_conversation(client, "original")
    sid = await new_session(client, cid)
    await say(client, sid, MARKER)
    await end(client, sid)
    await client.app.state.db.run(change, cid)
    before = await db_rows(client)
    r = await decide(client, sid, True)
    assert r.status_code == 409 and r.json()["code"] == "conversation_changed"
    assert r.json()["detail"] == "This conversation changed since the session started. Nothing was saved."
    assert await db_rows(client) == before
    assert (await client.get(f"/sessions/{sid}")).json()["state"] == "ended"
    assert (await decide(client, sid, False)).json()["saved"] is False
    assert client.app.state.gate.held(cid) is None


# ------------------------------------------------------------------ shutdown failure → exit 1
@pytest.mark.parametrize("failed,code", [(False, 0), (True, 1)])
def test_main_exit_status_reports_failed_shutdown(monkeypatch, failed, code):
    import uvicorn

    import backend.__main__ as entry
    for k in [k for k in os.environ if k.startswith("JARVIS_")]:
        monkeypatch.delenv(k)

    def fake_run(app, **kwargs):
        assert kwargs["host"] == "127.0.0.1" and kwargs["port"] == 8001
        app.state.shutdown_failed = failed
    monkeypatch.setattr(uvicorn, "run", fake_run)
    assert entry.main([]) == code


async def test_lifespan_sets_shutdown_failed_when_close_fails(make_client, tmp_path, monkeypatch):
    from backend.storage.database import Database, FatalShutdownError
    real_close = Database.close
    holder = {}

    async def failing_close(self):
        holder["db"] = self
        await real_close(self)
        raise FatalShutdownError("injected")
    monkeypatch.setattr(Database, "close", failing_close)
    async with make_client(db_path=db_path_in(tmp_path)) as c:
        app = c.app
    assert app.state.shutdown_failed is True


async def test_session_ids_masked_in_access_log(client, jarvis_logs):
    sid = await new_session(client)
    await say(client, sid)
    await client.get(f"/sessions/{sid}")
    await end(client, sid)
    await decide(client, sid, False)
    assert sid not in jarvis_logs.text
    assert "GET /sessions/:id -> 200" in jarvis_logs.text
    assert "POST /sessions/:id/decision -> 200" in jarvis_logs.text
