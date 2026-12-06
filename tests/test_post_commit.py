"""Failures after a commit point are warnings, never failed operations (design §4.7), and the
backup just made survives pruning (G3). The API part of the planned file belongs to S11/S12."""
import io
import os
import sqlite3

import pytest

from backend.config import Settings
from backend.storage import backup as bk
from backend.storage import commands
from backend.storage import repositories as repo
from backend.storage.backup import BACKUP_NAME_RE, BackupError, make_backup
from backend.storage.database import Database
from backend.storage.migrations import MIGRATIONS, Migration
from p1_support import db_path_in, other_process_can_lock
from s5_support import YES, backups_dir, turn

pytestmark = pytest.mark.anyio
V2 = Migration(2, "add_notes", ("CREATE TABLE notes (x INTEGER) STRICT",))


async def _started(path, **kw):
    db = Database(Settings(db_path=path), **kw)
    await db.start()
    return db


async def _backup(db, keep=5):
    return await db.run(lambda c: make_backup(c, db.data, max_bytes=2**30, keep=keep))


def _backups(path):
    return sorted(n for n in os.listdir(backups_dir(path)) if BACKUP_NAME_RE.match(n))


def _temps(path):
    return [n for n in os.listdir(backups_dir(path)) if n.endswith(".tmp")]


def _fail_unlink_of_temps(monkeypatch):
    real = os.unlink

    def unlink(name, *a, **k):
        if str(name).endswith(".tmp"):
            raise PermissionError("injected")
        return real(name, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    return lambda: monkeypatch.setattr(os, "unlink", real)


# ------------------------------------------------------------------ backup cleanup
async def test_temp_unlink_failure_is_only_a_warning(tmp_path, monkeypatch, jarvis_logs):
    path = db_path_in(tmp_path)
    db = await _started(path)
    try:
        undo = _fail_unlink_of_temps(monkeypatch)
        name = await _backup(db)
        assert _backups(path) == [name] and len(_temps(path)) == 1
        assert "could not remove backup temp: PermissionError" in jarvis_logs.text
        undo()
        second = await _backup(db)                                # the next run removes the stale temp
        assert _temps(path) == [] and _backups(path) == sorted([name, second])
    finally:
        await db.close()


async def test_migration_runs_although_backup_cleanup_fails(tmp_path, monkeypatch, jarvis_logs):
    path = db_path_in(tmp_path)
    await (await _started(path)).close()
    _fail_unlink_of_temps(monkeypatch)

    def no_prune(*a, **k):
        raise PermissionError("injected")
    monkeypatch.setattr(bk, "prune", no_prune)
    db = await _started(path, migrations=MIGRATIONS + (V2,))
    assert db.user_version == 2
    await db.close()
    assert len(_backups(path)) == 1 and "could not prune old backups" in jarvis_logs.text


async def test_lost_pre_migration_backup_stops_the_migration(tmp_path, monkeypatch):      # G3
    path = db_path_in(tmp_path)
    await (await _started(path)).close()
    monkeypatch.setattr(bk, "prune", lambda bfd, keep, just_made: os.unlink(just_made, dir_fd=bfd))
    with pytest.raises(BackupError, match="disappeared; nothing was migrated"):
        await _started(path, migrations=MIGRATIONS + (V2,))
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    c.close()
    assert other_process_can_lock(path + ".lock")


# ------------------------------------------------------------------ pruning and the clock (G3)
def _clock(monkeypatch, start):
    now = {"t": start}
    monkeypatch.setattr(bk.time, "time", lambda: now["t"])
    return now


@pytest.mark.parametrize("keep", [1, 2])
async def test_new_backup_survives_a_clock_that_moved_backwards(tmp_path, monkeypatch, jarvis_logs, keep):
    path = db_path_in(tmp_path)
    db = await _started(path)
    real = bk.time.time()
    try:
        with monkeypatch.context() as m:
            now = _clock(m, real)
            old = []
            for i in range(3):
                now["t"] = real + i
                old.append(await _backup(db, keep=3))
            assert "clock moved backwards" not in jarvis_logs.text
            now["t"] = real - 86400
            new = await _backup(db, keep=keep)
        assert _backups(path) == sorted([new] + (old[-1:] if keep == 2 else []))
        assert new < min(old)                                     # it really sorts oldest
        assert "older timestamp than 3 existing backup(s): the clock moved backwards" in jarvis_logs.text
        assert os.lstat(os.path.join(backups_dir(path), new)).st_ino == new.identity.ino
    finally:
        await db.close()


async def test_normal_pruning_keeps_the_newest(tmp_path, monkeypatch, jarvis_logs):
    path = db_path_in(tmp_path)
    db = await _started(path)
    real = bk.time.time()
    try:
        with monkeypatch.context() as m:
            now = _clock(m, real)
            made = []
            for i in range(6):
                now["t"] = real + i
                made.append(await _backup(db, keep=3))
        assert _backups(path) == made[-3:] and "clock" not in jarvis_logs.text
    finally:
        await db.close()


async def test_migration_after_the_clock_moved_backwards_keeps_its_backup(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    db = await _started(path)
    real = bk.time.time()
    with monkeypatch.context() as m:
        now = _clock(m, real)
        old = await _backup(db, keep=1)
        await db.close()
        now["t"] = real - 86400
        db = Database(Settings(db_path=path, backup_keep=1), migrations=MIGRATIONS + (V2,))
        await db.start()
    await db.close()
    (kept,) = _backups(path)
    assert kept < old and "-v1-" in kept


# ------------------------------------------------------------------ cleanup after a repair (S4 Finding 3)
def _broken_checkpoint(c):
    raise sqlite3.OperationalError("injected")


async def test_checkpoint_failure_after_a_repair_is_only_a_warning(tmp_path, monkeypatch, jarvis_logs):
    path = db_path_in(tmp_path)
    db = await _started(path)
    await db.run(repo.save_session, "a" * 32, None, False, "t", [turn(1)], 50)
    await db.run(lambda c: c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                                     "VALUES (?, 'user', 'unanswered', 99)", ("a" * 32,)))
    await db.close()
    monkeypatch.setattr(repo, "checkpoint_truncate", _broken_checkpoint)
    out = io.StringIO()
    assert await commands.repair_incomplete_async(Settings(db_path=path), YES, out) == 0
    assert "repaired 1 conversation(s)" in out.getvalue()
    assert "cleanup failed (repair): OperationalError" in jarvis_logs.text
    db = await _started(path)                                     # the repair was committed
    assert db.incomplete_conversations == 0
    assert await db.run(lambda c: c.execute("SELECT count(*) FROM messages").fetchone()[0]) == 2
    await db.close()


async def test_database_keeps_working_after_a_failed_cleanup_job(tmp_path, jarvis_logs):
    db = await _started(db_path_in(tmp_path))
    db.submit_cleanup(_broken_checkpoint, reason="test")
    await db.run(repo.save_session, "a" * 32, None, False, "t", [turn(1)], 50)
    assert "cleanup failed (test): OperationalError" in jarvis_logs.text
    await db.close()                                              # nothing is left outstanding
    assert not db.lock_retained


# ------------------------------------------------------------------ API part (S12)
def _api_imports():
    import backend.api.conversations as conv_api
    from p1_support import db_rows, saved_conversation
    return conv_api, db_rows, saved_conversation


@pytest.mark.parametrize("kind", ["conversation", "memory"])
async def test_checkpoint_failure_after_delete_still_204(client, monkeypatch, jarvis_logs, kind):
    conv_api, db_rows, saved_conversation = _api_imports()

    def failing(conn):
        raise sqlite3.OperationalError("checkpoint injected")
    monkeypatch.setattr(conv_api, "checkpoint_truncate", failing)
    if kind == "conversation":
        url = f"/conversations/{await saved_conversation(client, 'hello')}"
    else:
        url = f"/memories/{(await client.post('/memories', json={'content': 'x'})).json()['id']}"
    r = await client.delete(url)
    assert r.status_code == 204
    await client.app.state.db.run(lambda c: None)            # the cleanup job has run
    assert (await client.get(url)).status_code == 404
    assert "cleanup failed (delete): OperationalError" in jarvis_logs.text
    assert any(rec.levelname == "WARNING" and "cleanup failed" in rec.getMessage()
               for rec in jarvis_logs.records)
    assert "checkpoint injected" not in jarvis_logs.text
    assert (await client.post("/memories", json={"content": "next request works"})).status_code == 201


@pytest.mark.parametrize("kind", ["conversation", "memory"])
async def test_checkpoint_busy_after_delete_is_info(client, monkeypatch, jarvis_logs, kind):
    conv_api, db_rows, saved_conversation = _api_imports()
    monkeypatch.setattr(conv_api, "checkpoint_truncate", lambda conn: (1, 10, 3))
    if kind == "conversation":
        url = f"/conversations/{await saved_conversation(client, 'hello')}"
    else:
        url = f"/memories/{(await client.post('/memories', json={'content': 'x'})).json()['id']}"
    assert (await client.delete(url)).status_code == 204
    await client.app.state.db.run(lambda c: None)
    assert any(rec.levelname == "INFO" and "checkpoint after delete busy" in rec.getMessage()
               for rec in jarvis_logs.records)


class _FailCommit:
    def __init__(self, conn):
        self._c = conn

    def execute(self, sql, *a):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("disk I/O error")
        return self._c.execute(sql, *a)


@pytest.mark.parametrize("op", ["rename", "delete", "memory_create", "memory_update", "memory_delete"])
async def test_failed_commit_is_503_and_changes_nothing(client, monkeypatch, op):
    import backend.api.memories as mem_api
    conv_api, db_rows, saved_conversation = _api_imports()
    cid = await saved_conversation(client, "hello")
    mid = (await client.post("/memories", json={"content": "orig"})).json()["id"]
    before = await db_rows(client)
    target = {"rename": (conv_api, "rename_conversation"), "delete": (conv_api, "delete_conversation"),
              "memory_create": (mem_api, "create_memory"), "memory_update": (mem_api, "update_memory"),
              "memory_delete": (mem_api, "delete_memory")}[op]
    real = getattr(*target)
    monkeypatch.setattr(*target, lambda c, *a: real(_FailCommit(c), *a))
    r = {"rename": lambda: client.patch(f"/conversations/{cid}", json={"title": "new"}),
         "delete": lambda: client.delete(f"/conversations/{cid}"),
         "memory_create": lambda: client.post("/memories", json={"content": "new"}),
         "memory_update": lambda: client.patch(f"/memories/{mid}", json={"content": "new"}),
         "memory_delete": lambda: client.delete(f"/memories/{mid}")}[op]
    resp = await r()
    assert resp.status_code == 503 and resp.json()["code"] == "storage_unavailable"
    assert "disk" not in resp.text
    assert await db_rows(client) == before
    assert len(client.app.state.gate) == 0
