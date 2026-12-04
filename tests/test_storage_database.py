"""SQLite worker: pragmas, thread ownership, non-blocking, rollback, identity, clean close."""
import asyncio
import os
import sqlite3
import threading
import time

import pytest

from backend.config import Settings
from backend.storage import database as dbmod
from backend.storage.database import Database, DatabaseLockedError
from backend.storage.migrations import MIGRATIONS, Migration
from backend.storage.files import StorageStartupError
from p1_support import db_path_in, mode, other_process_can_lock, real_dir, umask

pytestmark = pytest.mark.anyio


def _pragmas(c):
    return {n: c.execute(f"PRAGMA {n}").fetchone()[0]
            for n in ("foreign_keys", "synchronous", "secure_delete", "trusted_schema",
                      "recursive_triggers", "busy_timeout", "journal_mode")}


@pytest.mark.parametrize("in_memory", [True, False])
async def test_pragmas_read_back(tmp_path, in_memory):
    db = Database(Settings(db_path=None if in_memory else db_path_in(tmp_path)))
    await db.start()
    try:
        p = await db.run(_pragmas)
        assert (p["foreign_keys"], p["synchronous"], p["secure_delete"], p["trusted_schema"],
                p["recursive_triggers"], p["busy_timeout"]) == (1, 2, 1, 0, 0, 5000)
        assert p["journal_mode"] == ("memory" if in_memory else "wal")
    finally:
        await db.close()


async def test_sidecars_are_0600_while_open_even_with_open_umask(tmp_path):     # A8
    path = db_path_in(tmp_path)
    with umask(0o000):
        db = Database(Settings(db_path=path))
        await db.start()
        try:
            await db.run(lambda c: (c.execute("BEGIN IMMEDIATE"),
                                    c.execute("INSERT INTO conversations VALUES (?,?,?,?)",
                                              ("0" * 32, "t", 1, 1)),
                                    c.execute("COMMIT")))
            for suffix in ("-wal", "-shm"):
                assert os.path.exists(path + suffix)
                assert mode(path + suffix) == 0o600
            assert mode(path) == 0o600
        finally:
            await db.close()


async def test_jobs_run_on_owner_thread_and_connection_is_bound(tmp_path):
    db = Database(Settings())
    await db.start()
    try:
        tids = await asyncio.gather(*[db.run(lambda c: threading.get_ident()) for _ in range(20)])
        assert set(tids) == {db._owner_tid} and db._owner_tid != threading.get_ident()
        with pytest.raises(AssertionError, match="wrong thread"):
            db._invoke(lambda c: None, ())
        conn = await db.run(lambda c: c)
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")                              # check_same_thread
    finally:
        await db.close()


async def test_slow_job_does_not_block_event_loop():
    db = Database(Settings())
    await db.start()
    try:
        job = db.run(lambda c: time.sleep(0.5))
        ticks = 0
        start = time.perf_counter()

        async def ticker():
            nonlocal ticks
            while time.perf_counter() - start < 0.4:
                await asyncio.sleep(0.01)
                ticks += 1
        await asyncio.gather(job, ticker())
        assert ticks >= 20                                        # loop kept running every ~10 ms
    finally:
        await db.close()


async def test_worker_survives_exception_and_rolls_back():
    db = Database(Settings())
    await db.start()

    def bad(c):
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO conversations VALUES (?,?,?,?)", ("1" * 32, "t", 1, 1))
        raise RuntimeError("boom")
    try:
        with pytest.raises(RuntimeError):
            await db.run(bad)
        assert await db.run(lambda c: (c.in_transaction,
                                       c.execute("SELECT count(*) FROM conversations").fetchone()[0])
                            ) == (False, 0)
    finally:
        await db.close()


async def test_in_memory_mode_logs_warning(jarvis_logs):
    db = Database(Settings())
    await db.start()
    await db.close()
    assert "persistence disabled" in jarvis_logs.text


async def test_clean_close_releases_lock_and_exits_worker(tmp_path):
    path = db_path_in(tmp_path)
    db = Database(Settings(db_path=path))
    await db.start()
    assert not other_process_can_lock(path + ".lock")
    await db.close()
    assert db._conn_closed and not db._worker_thread.is_alive() and not db.lock_retained
    assert other_process_can_lock(path + ".lock")
    assert not os.path.exists(path + "-wal")                     # TRUNCATE checkpoint + close


async def test_second_instance_refused(tmp_path):
    path = db_path_in(tmp_path)
    first = Database(Settings(db_path=path))
    await first.start()
    try:
        second = Database(Settings(db_path=path))
        with pytest.raises(StorageStartupError, match="another JARVIS instance"):
            await second.start()
        assert not second._worker_thread.is_alive()
    finally:
        await first.close()


async def test_file_swapped_during_open_refused(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    real_connect = sqlite3.connect

    def swapping_connect(target, *a, **k):
        if target == dbmod._rw_uri(path):
            other = path + ".other"
            with open(other, "wb"):
                pass
            os.chmod(other, 0o600)
            os.replace(other, path)                               # a different inode at the name
        return real_connect(target, *a, **k)
    monkeypatch.setattr(dbmod.sqlite3, "connect", swapping_connect)
    db = Database(Settings(db_path=path))
    with pytest.raises(StorageStartupError, match="changed while it was being opened"):
        await db.start()
    assert other_process_can_lock(path + ".lock")                # failed start released the lock


async def test_failed_start_releases_lock_and_allows_restart(tmp_path):
    path = db_path_in(tmp_path)
    os.makedirs(os.path.dirname(path), mode=0o700)
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE foreign_thing (x)")
    c.close()
    os.chmod(path, 0o600)
    db = Database(Settings(db_path=path))
    with pytest.raises(StorageStartupError, match="not a JARVIS database"):
        await db.start()
    assert not db.lock_retained and other_process_can_lock(path + ".lock")


async def test_corrupt_file_refused_with_restore_hint(tmp_path):
    path = db_path_in(tmp_path)
    db = Database(Settings(db_path=path))
    await db.start()
    await db.close()
    with open(path, "r+b") as f:
        f.seek(0)
        f.write(b"\x00" * 100)                                    # destroy the header
    db = Database(Settings(db_path=path))
    with pytest.raises(StorageStartupError, match="restore"):
        await db.start()


# ------------------------------------------- S3 correction 1: lock timeout ≠ corruption
V2 = Migration(2, "add_notes", ("CREATE TABLE notes (x INTEGER) STRICT",))


def _short_busy_timeout(monkeypatch, ms=100):
    pragmas = tuple((n, str(ms) if n == "busy_timeout" else v, ms if n == "busy_timeout" else e)
                    for n, v, e in dbmod._PRAGMAS)
    monkeypatch.setattr(dbmod, "_PRAGMAS", pragmas)


def _user_version(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


async def test_write_lock_during_migration_is_reported_as_locked(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    await (await _fresh(path)).close()
    _short_busy_timeout(monkeypatch)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")                             # another program holds the write lock
    try:
        db = Database(Settings(db_path=path), migrations=MIGRATIONS + (V2,), backup=lambda d: None)
        with pytest.raises(DatabaseLockedError) as e:
            await db.start()
        assert "restore" not in str(e.value).lower().replace("no restore is needed", "")
        assert "locked by another program" in str(e.value)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert _user_version(path) == 1                               # migration rolled back
    assert other_process_can_lock(path + ".lock")


async def test_exclusive_lock_at_open_is_reported_as_locked(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    await (await _fresh(path)).close()
    _short_busy_timeout(monkeypatch)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(DatabaseLockedError):
            await Database(Settings(db_path=path)).start()
    finally:
        holder.execute("COMMIT")
        holder.close()
    assert other_process_can_lock(path + ".lock")
    db = await _fresh(path)                                       # fine once the lock is gone
    await db.close()


def _raising(err):
    class Raising(Database):
        def _startup_steps(self):
            raise err
    return Raising


@pytest.mark.parametrize("code", [5, 6, 517, 262])               # BUSY, LOCKED, BUSY_SNAPSHOT, LOCKED_SHAREDCACHE
async def test_busy_codes_classified_as_locked(code):
    err = sqlite3.OperationalError("database is locked")
    err.sqlite_errorcode = code
    with pytest.raises(DatabaseLockedError):
        await _raising(err)(Settings()).start()


@pytest.mark.parametrize("err_type,code", [(sqlite3.DatabaseError, 11), (sqlite3.DatabaseError, 26),
                                           (sqlite3.OperationalError, 10)])   # CORRUPT, NOTADB, IOERR
async def test_other_errors_keep_restore_hint(err_type, code):
    err = err_type("simulated")
    err.sqlite_errorcode = code
    with pytest.raises(StorageStartupError, match="restore") as e:
        await _raising(err)(Settings()).start()
    assert not isinstance(e.value, DatabaseLockedError)


async def test_genuine_corruption_is_not_reported_as_locked(tmp_path):
    path = db_path_in(tmp_path)
    await (await _fresh(path)).close()
    with open(path, "r+b") as f:
        f.write(b"\x00" * 100)
    with pytest.raises(StorageStartupError, match="restore") as e:
        await Database(Settings(db_path=path)).start()
    assert not isinstance(e.value, DatabaseLockedError)


# ------------------------------------------- S3 correction 2: open with mode=rw
async def test_connect_uses_rw_uri(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(dbmod.sqlite3, "connect", lambda t, *a, **k: (seen.append((t, k.get("uri"))),
                                                                       real(t, *a, **k))[1])
    db = Database(Settings(db_path=path))
    await db.start()
    await db.close()
    assert seen[0] == (dbmod._rw_uri(path), True)
    assert seen[0][0].startswith("file:/") and seen[0][0].endswith("?mode=rw")


async def test_database_disappearing_before_connect_is_not_recreated(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    real = sqlite3.connect

    def vanish_then_connect(target, *a, **k):
        if target == dbmod._rw_uri(path):
            os.unlink(path)                                       # removed after validation
        return real(target, *a, **k)
    monkeypatch.setattr(dbmod.sqlite3, "connect", vanish_then_connect)
    db = Database(Settings(db_path=path))
    with pytest.raises(StorageStartupError) as e:
        await db.start()
    msg = str(e.value)
    assert msg.startswith("JARVIS could not open the existing database file")
    assert "may have disappeared or become inaccessible" in msg
    assert "restore" not in msg.lower() and "corrupt" not in msg.lower()
    assert not isinstance(e.value, DatabaseLockedError)
    assert not os.path.exists(path)                               # SQLite did not recreate it
    assert other_process_can_lock(path + ".lock")
    monkeypatch.setattr(dbmod.sqlite3, "connect", real)
    db = await _fresh(path)                                       # normal secure creation still works
    assert mode(path) == 0o600
    await db.close()


@pytest.mark.parametrize("dirname", ["dir with spaces", "per%20cent", "amp & ü 'quote'", "100% sure"])
async def test_paths_with_special_characters(tmp_path, dirname):
    path = os.path.join(str(real_dir(tmp_path)), dirname, "data", "jarvis.db")
    os.makedirs(os.path.dirname(os.path.dirname(path)))
    db = Database(Settings(db_path=path))
    await db.start()
    await db.run(lambda c: (c.execute("BEGIN IMMEDIATE"),
                            c.execute("INSERT INTO conversations VALUES (?, 't', 1, 1)", ("a" * 32,)),
                            c.execute("COMMIT")))
    await db.close()
    assert sorted(os.listdir(os.path.dirname(path))) == ["backups", "jarvis.db", "jarvis.db.lock"]
    c = sqlite3.connect(path)
    try:
        assert c.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1
    finally:
        c.close()
    assert sorted(os.listdir(str(real_dir(tmp_path)))) == [dirname]   # nothing at a decoded path


_URI_SENSITIVE = ["a#b", "q?x=1", "100% sure", "per%20cent", "sp ace", "amp&eq=1;semi", "ü'quote'",
                  "plus+tilde~", "brackets[1]"]


@pytest.mark.parametrize("name", _URI_SENSITIVE)
def test_rw_uri_quotes_uri_sensitive_characters(tmp_path, name):
    base = real_dir(tmp_path)
    folder = os.path.join(str(base), name)
    os.mkdir(folder)
    path = os.path.join(folder, "x.db")
    uri = dbmod._rw_uri(path)
    assert "#" not in uri and uri.count("?") == 1 and uri.endswith("?mode=rw")
    with pytest.raises(sqlite3.OperationalError) as e:          # missing: not created
        sqlite3.connect(uri, uri=True).execute("PRAGMA schema_version")
    assert dbmod._primary_code(e.value) == 14 and not os.path.exists(path)
    open(path, "wb").close()
    c = sqlite3.connect(uri, uri=True)
    try:
        assert c.execute("PRAGMA database_list").fetchone()[2] == path   # the literal path
    finally:
        c.close()
    assert sorted(os.listdir(str(base))) == [name]


@pytest.mark.parametrize("path", ["/tmp/a#b/data/jarvis.db", "/tmp/q?x/data/jarvis.db"])
def test_hash_and_question_mark_paths_refused_by_config(path):
    from backend.config import ConfigError
    with pytest.raises(ConfigError):
        Settings(db_path=path)


async def test_cantopen_is_not_classified_as_lock():
    err = sqlite3.OperationalError("unable to open database file")
    err.sqlite_errorcode = 14
    assert not dbmod._is_busy(err)
    with pytest.raises(StorageStartupError) as e:
        await _raising(err)(Settings()).start()
    assert not isinstance(e.value, DatabaseLockedError)


async def _fresh(path):
    db = Database(Settings(db_path=path))
    await db.start()
    return db
