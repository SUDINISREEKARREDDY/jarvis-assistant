"""S11: deleting conversations and memories (design §6.3, §7.9, §7.15, §13.2 test_deletion)."""
from __future__ import annotations

import asyncio
import sqlite3
import threading

import pytest

import backend.api.conversations as conv_api
from backend.errors import CATALOGUE
from p1_support import (db_path_in, db_rows, decide, end, new_session, raw_bytes, saved_conversation, say)

pytestmark = pytest.mark.anyio
MARKER = "deletion-marker-3e9d71"


def err(r, code):
    assert r.status_code == CATALOGUE[code][0], r.text
    assert r.json()["code"] == code
    return r.json()


async def _flush(client):
    await client.app.state.db.run(lambda c: None)       # FIFO worker: queued cleanup has run


async def test_delete_removes_conversation_and_messages(client):
    keep = await saved_conversation(client, "keep me")
    cid = await saved_conversation(client, "delete me", "and me")
    r = await client.post("/memories", json={"content": "a memory"})
    assert r.status_code == 201
    r = await client.delete(f"/conversations/{cid}")
    assert r.status_code == 204 and r.content == b""
    err(await client.get(f"/conversations/{cid}"), "conversation_not_found")
    err(await client.get(f"/conversations/{cid}/messages"), "conversation_not_found")
    err(await client.delete(f"/conversations/{cid}"), "conversation_not_found")
    rows = await db_rows(client)
    assert [c[0] for c in rows["conversations"]] == [keep]
    assert all(m[1] == keep for m in rows["messages"])
    assert len(rows["memories"]) == 1
    fk = await client.app.state.db.run(lambda c: c.execute("PRAGMA foreign_key_check").fetchall())
    assert fk == []
    err(await client.post("/sessions", json={"conversation_id": cid}), "conversation_not_found")


async def test_raw_bytes_after_checkpoint(make_client, tmp_path):
    path = db_path_in(tmp_path)
    conv_marker, mem_marker = (MARKER + "-conv").encode(), (MARKER + "-mem").encode()
    async with make_client(db_path=path) as c:
        cid = await saved_conversation(c, f"{MARKER}-conv in a message")
        m = (await c.post("/memories", json={"content": f"{MARKER}-mem memory"})).json()
        await _flush(c)
        assert conv_marker in raw_bytes(path) and mem_marker in raw_bytes(path)
        assert (await c.delete(f"/conversations/{cid}")).status_code == 204
        await _flush(c)
        assert conv_marker not in raw_bytes(path)             # its own checkpoint cleared it
        assert mem_marker in raw_bytes(path)
        assert (await c.delete(f"/memories/{m['id']}")).status_code == 204
        await _flush(c)
        assert mem_marker not in raw_bytes(path)
    assert MARKER.encode() not in raw_bytes(path)


async def test_delete_while_resumed_session_open_is_409_then_works(client):
    cid = await saved_conversation(client, "hello")
    sid = await new_session(client, cid)
    await say(client, sid, "more")
    r = await client.delete(f"/conversations/{cid}")
    err(r, "conversation_busy")
    assert r.headers["retry-after"] == "5"
    await end(client, sid)
    assert (await decide(client, sid, True)).json()["saved"] is True      # the turn is saved
    assert len((await db_rows(client))["messages"]) == 4
    assert (await client.delete(f"/conversations/{cid}")).status_code == 204
    assert (await db_rows(client))["messages"] == []


async def test_rename_and_resume_while_delete_runs(client, monkeypatch):
    cid = await saved_conversation(client, "hello")
    real = conv_api.delete_conversation
    hold, entered = threading.Event(), threading.Event()

    def slow(conn, cid_):
        entered.set()
        assert hold.wait(10)
        return real(conn, cid_)
    monkeypatch.setattr(conv_api, "delete_conversation", slow)
    task = asyncio.create_task(client.delete(f"/conversations/{cid}"))
    while not entered.is_set():
        await asyncio.sleep(0.001)
    assert client.app.state.gate.held(cid) == "delete"
    err(await client.patch(f"/conversations/{cid}", json={"title": "x"}), "conversation_busy")
    err(await client.post("/sessions", json={"conversation_id": cid}), "conversation_busy")
    err(await client.delete(f"/conversations/{cid}"), "conversation_busy")
    hold.set()
    assert (await task).status_code == 204
    assert client.app.state.gate.held(cid) is None
    err(await client.post("/sessions", json={"conversation_id": cid}), "conversation_not_found")


async def test_cancelled_delete_keeps_lock_until_job_finishes(client, monkeypatch):
    cid = await saved_conversation(client, "hello")
    real = conv_api.delete_conversation
    hold, entered = threading.Event(), threading.Event()

    def slow(conn, cid_):
        entered.set()
        assert hold.wait(10)
        return real(conn, cid_)
    monkeypatch.setattr(conv_api, "delete_conversation", slow)
    task = asyncio.create_task(client.delete(f"/conversations/{cid}"))
    while not entered.is_set():
        await asyncio.sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.app.state.gate.held(cid) == "delete"        # the job still owns it
    hold.set()
    for _ in range(500):
        if client.app.state.gate.held(cid) is None:
            break
        await asyncio.sleep(0.01)
    assert client.app.state.gate.held(cid) is None
    assert (await db_rows(client))["conversations"] == []      # the delete committed


class _FailBeforeCommit:
    def __init__(self, conn):
        self._c = conn

    def execute(self, sql, *a):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("disk I/O error")
        return self._c.execute(sql, *a)


async def test_failure_inside_transaction_leaves_everything(client, monkeypatch):
    cid = await saved_conversation(client, "hello", "again")
    before = await db_rows(client)
    real = conv_api.delete_conversation
    monkeypatch.setattr(conv_api, "delete_conversation", lambda c, i: real(_FailBeforeCommit(c), i))
    r = await client.delete(f"/conversations/{cid}")
    assert r.status_code == 503 and r.json()["code"] == "storage_unavailable"
    assert await db_rows(client) == before
    assert client.app.state.gate.held(cid) is None
    monkeypatch.undo()
    assert (await client.delete(f"/conversations/{cid}")).status_code == 204


async def test_memory_delete_does_not_touch_conversations(client):
    cid = await saved_conversation(client, "hello")
    m = (await client.post("/memories", json={"content": "x"})).json()
    before = (await db_rows(client))["messages"]
    assert (await client.delete(f"/memories/{m['id']}")).status_code == 204
    assert (await db_rows(client))["messages"] == before
    assert (await client.get(f"/conversations/{cid}")).status_code == 200
