"""Incomplete conversations: --repair-incomplete (design §4.8, Part A/B). API part is added at S10."""
import io
import os
import sqlite3

import pytest

from backend.config import Settings
from backend.secret_scanner import redact
from backend.storage import commands
from backend.storage import repositories as repo
from backend.storage.database import Database
from p1_support import db_path_in, other_process_can_lock

pytestmark = pytest.mark.anyio
YES = lambda q: True        # noqa: E731
NO = lambda q: False        # noqa: E731


def _turn(i):
    return repo.SavedTurn(redact(f"q{i}")[0], redact(f"a{i}")[0], False, False, "qwen3:4b", "stop",
                          None, None, 10 + i, 11 + i)


async def _setup(path, shapes):
    """shapes: {cid: roles-after-complete-turns}, e.g. {"a"*32: ["user"]} adds one dangling user."""
    db = Database(Settings(db_path=path))
    await db.start()
    for cid, extra in shapes.items():
        await db.run(repo.save_session, cid, None, False, "t", [_turn(1)], 50)
        for role in extra:
            await db.run(_raw_insert, cid, role)
    await db.close()


def _raw_insert(c, cid, role):
    # Bypasses the alternation trigger the way a buggy external tool would.
    c.execute("DROP TRIGGER messages_alternate_roles")
    try:
        c.execute("INSERT INTO messages (conversation_id, role, content, created_at, model) "
                  "VALUES (?, ?, 'dangling', 99, ?)", (cid, role, "m" if role == "assistant" else None))
    finally:
        from backend.storage.migrations import SCHEMA_0001
        c.execute([s for s in SCHEMA_0001 if "messages_alternate_roles" in s][0])


def _digest(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return repo.messages_digest(c)
    finally:
        c.close()


def _backups(path):
    return [n for n in os.listdir(os.path.join(os.path.dirname(path), "backups")) if n.startswith("jarvis-")]


async def _repair(path, confirm=YES, hook=None):
    out = io.StringIO()
    code = await commands.repair_incomplete_async(Settings(db_path=path), confirm, out,
                                                  before_begin_hook=hook)
    return code, out.getvalue()


async def test_repairs_only_trailing_user_message(tmp_path):
    path = db_path_in(tmp_path)
    a, b = "a" * 32, "b" * 32
    await _setup(path, {a: ["user"], b: []})
    c = sqlite3.connect(path)
    keep = repo.messages_digest(c, exclude_ids=[r[0] for r in c.execute(
        "SELECT id FROM messages WHERE content = 'dangling'")])
    c.close()
    code, out = await _repair(path)
    assert code == 0 and "repaired 1 conversation(s)" in out and len(_backups(path)) == 1
    assert _digest(path) == keep                       # every other message byte-identical
    db = Database(Settings(db_path=path))
    await db.start()
    assert db.incomplete_conversations == 0
    await db.close()


async def test_single_unanswered_message_leaves_empty_conversation(tmp_path):
    path = db_path_in(tmp_path)
    db = Database(Settings(db_path=path))
    await db.start()
    await db.run(lambda c: (c.execute("INSERT INTO conversations VALUES (?, 't', 1, 1)", ("c" * 32,)),
                            c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                                      "VALUES (?, 'user', 'only', 1)", ("c" * 32,))))
    await db.close()
    code, _ = await _repair(path)
    assert code == 0
    c = sqlite3.connect(path)
    assert c.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    c.close()


@pytest.mark.parametrize("extra", [["user", "user"], ["user", "user", "user"]])
async def test_consecutive_unanswered_refused_before_backup(tmp_path, extra):
    path = db_path_in(tmp_path)
    await _setup(path, {"a" * 32: extra})
    before = _digest(path)
    code, out = await _repair(path)
    assert code == 1 and "consecutive_user" in out
    assert _digest(path) == before and _backups(path) == []


async def test_user_user_conversation_refused(tmp_path):
    path = db_path_in(tmp_path)
    db = Database(Settings(db_path=path))
    await db.start()
    await db.run(lambda c: c.execute("INSERT INTO conversations VALUES (?, 't', 1, 1)", ("d" * 32,)))
    await db.run(lambda c: c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                                     "VALUES (?, 'user', 'first', 1)", ("d" * 32,)))
    await db.run(_raw_insert, "d" * 32, "user")
    await db.close()
    before = _digest(path)
    code, out = await _repair(path)
    assert code == 1 and _digest(path) == before


async def test_mixed_fixable_and_irregular_refuses_everything(tmp_path):
    path = db_path_in(tmp_path)
    await _setup(path, {"a" * 32: ["user"], "b" * 32: ["user", "user"]})
    before = _digest(path)
    code, _ = await _repair(path)
    assert code == 1 and _digest(path) == before


async def test_change_after_check_rolls_back_inside_transaction(tmp_path):
    path = db_path_in(tmp_path)
    await _setup(path, {"a" * 32: ["user"]})
    before = _digest(path)

    def sneak(c):
        _raw_insert(c, "a" * 32, "user")                # now [u, a, u, u]
    code, out = await _repair(path, hook=sneak)
    assert code == 1 and "changed since backup" in out and len(_backups(path)) == 1
    c = sqlite3.connect(path)
    assert c.execute("SELECT count(*) FROM messages WHERE content = 'dangling'").fetchone()[0] == 2
    c.close()


async def test_failure_midway_rolls_back_all(tmp_path):
    path = db_path_in(tmp_path)
    shapes = {f"{i:032x}": ["user"] for i in range(50)}
    await _setup(path, shapes)
    before = _digest(path)

    def fail_at_37(c):
        # Connection-local TEMP trigger: aborts the 37th DELETE inside the repair transaction.
        c.execute("CREATE TEMP TABLE deletes (n INTEGER)")
        c.execute("INSERT INTO deletes VALUES (0)")
        c.execute("CREATE TEMP TRIGGER fail37 BEFORE DELETE ON main.messages BEGIN "
                  "UPDATE deletes SET n = n + 1; "
                  "SELECT RAISE(ABORT, 'injected at 37') WHERE (SELECT n FROM deletes) >= 37; END")
    with pytest.raises(sqlite3.IntegrityError, match="injected at 37"):
        await _repair(path, hook=fail_at_37)
    assert _digest(path) == before
    c = sqlite3.connect(path)
    assert c.execute("SELECT count(*) FROM messages WHERE content = 'dangling'").fetchone()[0] == 50
    c.close()


async def test_planted_delete_trigger_refused(tmp_path):
    path = db_path_in(tmp_path)
    await _setup(path, {"a" * 32: ["user"]})

    def plant(c):
        c.execute("CREATE TRIGGER sneaky AFTER DELETE ON messages BEGIN DELETE FROM messages; END")
    code, out = await _repair(path, hook=plant)
    assert code == 1 and "unexpected database triggers" in out


async def test_refused_while_running_and_without_confirmation(tmp_path):
    path = db_path_in(tmp_path)
    await _setup(path, {"a" * 32: ["user"]})
    db = Database(Settings(db_path=path))
    await db.start()
    try:
        code, out = await _repair(path)
        assert code == 1 and "another JARVIS instance" in out
    finally:
        await db.close()
    before = _digest(path)
    code, out = await _repair(path, confirm=NO)
    assert code == 1 and "cancelled" in out and _digest(path) == before
    assert other_process_can_lock(path + ".lock")


async def test_backup_failure_prevents_repair(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    await _setup(path, {"a" * 32: ["user"]})
    before = _digest(path)
    from backend.storage import backup as bk

    def broken(*a, **k):
        raise bk.BackupError("disk full")
    monkeypatch.setattr(bk, "make_backup", broken)
    code, out = await _repair(path)
    assert code == 1 and "backup failed" in out and _digest(path) == before


# ------------------------------------------------------------------ API part (S10)
@pytest.mark.parametrize("extra", [["user"], ["user", "user"], ["assistant"]])
async def test_resume_of_incomplete_conversation_is_409(make_client, tmp_path, extra):
    from backend.errors import CATALOGUE
    path = db_path_in(tmp_path)
    cid = "a" * 32
    await _setup(path, {cid: extra})
    before = _digest(path)
    async with make_client(db_path=path) as c:
        r = await c.post("/sessions", json={"conversation_id": cid})
        assert r.status_code == 409
        assert r.json()["code"] == "conversation_incomplete"
        assert r.json()["detail"] == CATALOGUE["conversation_incomplete"][1]
        assert len(c.app.state.sessions) == 0
        assert c.app.state.gate.held(cid) is None              # the lock is released again
        r = await c.post("/sessions", json={"conversation_id": cid})
        assert r.status_code == 409 and r.json()["code"] == "conversation_incomplete"
    assert _digest(path) == before                              # nothing was repaired implicitly


async def test_after_repair_resume_works(make_client, tmp_path):
    path = db_path_in(tmp_path)
    cid = "b" * 32
    await _setup(path, {cid: ["user"]})
    code, _ = await _repair(path)
    assert code == 0
    async with make_client(db_path=path) as c:
        r = await c.post("/sessions", json={"conversation_id": cid})
        assert r.status_code == 201 and r.json()["turns"] == 1


async def test_complete_conversations_unaffected_by_an_incomplete_one(make_client, tmp_path):
    path = db_path_in(tmp_path)
    await _setup(path, {"c" * 32: ["user"], "d" * 32: []})
    async with make_client(db_path=path) as c:
        assert (await c.post("/sessions", json={"conversation_id": "d" * 32})).status_code == 201
