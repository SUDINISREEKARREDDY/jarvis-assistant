"""S12: failure recovery (design §13.2 test_failure_recovery)."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.storage.database import StorageStartupError
from p1_support import db_path_in, db_rows, decide, end, new_session, raw_bytes, saved_conversation, say

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parent.parent

_KILL = r"""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
import httpx
from backend.config import Settings
from backend.main import create_app

def ollama(request):
    if request.url.path == "/api/chat":
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "reply"}})
    return httpx.Response(404)

def uncommitted(conn):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO memories (id, content, created_at, updated_at) VALUES (?, ?, 1, 1)",
                 ("f" * 32, "uncommitted-marker-9b2e"))
    print("KILLING", flush=True)
    os._exit(0)                       # mid-transaction, from the database thread: no rollback, no close

async def main():
    app = create_app(Settings(db_path=sys.argv[2]), transport=httpx.MockTransport(ollama))
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    t = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=t, base_url="http://127.0.0.1:8001") as c:
        for i in range(3):
            sid = (await c.post("/sessions", json={})).json()["session_id"]
            for j in range(2):
                assert (await c.post("/chat", json={"message": f"c{i} t{j}", "session_id": sid})).status_code == 200
            await c.post(f"/sessions/{sid}/end")
            assert (await c.post(f"/sessions/{sid}/decision", json={"save": True})).json()["saved"] is True
        assert (await c.post("/memories", json={"content": "committed memory"})).status_code == 201
        await app.state.db.run(uncommitted)

asyncio.run(main())
"""


async def test_kill_keeps_committed_data_and_drops_the_open_transaction(make_client, tmp_path):
    path = db_path_in(tmp_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    done = subprocess.run([sys.executable, "-I", "-c", _KILL, str(ROOT), path], capture_output=True,
                          text=True, timeout=60, env=env)
    assert done.returncode == 0 and "KILLING" in done.stdout, done.stderr[-2000:]
    async with make_client(db_path=path) as c:
        rows = await db_rows(c)
        assert len(rows["conversations"]) == 3 and len(rows["messages"]) == 12
        assert [m[1] for m in rows["memories"]] == ["committed memory"]
        ok = await c.app.state.db.run(lambda conn: conn.execute("PRAGMA integrity_check").fetchall())
        assert ok == [("ok",)]
        fk = await c.app.state.db.run(lambda conn: conn.execute("PRAGMA foreign_key_check").fetchall())
        assert fk == []
        assert (await c.get("/conversations")).json()["items"][0]["message_count"] == 4


async def test_corrupt_file_is_refused_at_startup_with_a_backup_hint(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        await saved_conversation(c, "hello")
    with open(path, "r+b") as f:
        f.write(b"\x00" * 100)                              # destroy the header
    with pytest.raises(StorageStartupError, match="restore") as e:
        async with make_client(db_path=path):
            pass
    assert "--restore-backup" in str(e.value) or "backup" in str(e.value).lower()


def _cap_pages(conn, n=None):
    if n is None:
        n = conn.execute("PRAGMA page_count").fetchone()[0]
    return conn.execute(f"PRAGMA max_page_count = {int(n)}").fetchone()[0]


async def test_disk_full_is_503_reads_work_and_writes_recover(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        keep = await saved_conversation(c, "already saved")
        sid = await new_session(c)
        for i in range(3):
            await say(c, sid, f"{i} " + "x" * 7000)
        await end(c, sid)
        await c.app.state.db.run(_cap_pages)                # "disk full" for JARVIS's connection
        before = await db_rows(c)
        r = await decide(c, sid, True)
        assert r.status_code == 503 and r.json()["code"] == "storage_unavailable"
        assert await db_rows(c) == before
        assert (await c.get("/conversations")).status_code == 200            # reads keep working
        assert (await c.get(f"/conversations/{keep}/messages")).status_code == 200
        assert (await c.get(f"/sessions/{sid}")).json()["state"] == "ended"
        await c.app.state.db.run(_cap_pages, 1_073_741_823)                  # room again
        r = await decide(c, sid, True)
        assert r.status_code == 200 and r.json()["message_count"] == 6


async def test_outside_write_lock_gives_503_after_busy_timeout(make_client, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        await saved_conversation(c, "hello")
        other = sqlite3.connect(path, isolation_level=None, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")                # another program holds the write lock
            started = time.monotonic()
            r = await c.post("/memories", json={"content": "blocked"})
            waited = time.monotonic() - started
            assert r.status_code == 503 and r.json()["code"] == "storage_unavailable"
            assert 4.0 <= waited <= 15.0
            assert (await c.get("/conversations")).status_code == 200        # WAL: reads still work
        finally:
            other.execute("ROLLBACK")
            other.close()
        assert (await c.post("/memories", json={"content": "blocked"})).status_code == 201
