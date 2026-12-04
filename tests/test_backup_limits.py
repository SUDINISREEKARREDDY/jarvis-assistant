"""Backup memory: size checks before allocation, stage order, buffer release, peak RSS (T-M1..T-M5)."""
import os
import sqlite3
import subprocess
import sys
import tracemalloc
from pathlib import Path

import pytest

from backend.config import Settings
from backend.storage import backup as bk
from backend.storage.backup import BackupError, BackupTooLarge, make_backup, restore_backup
from backend.storage.database import Database
from backend.storage.migrations import MIGRATIONS, Migration
from p1_support import db_path_in

pytestmark = pytest.mark.anyio
MiB = 2**20
ROOT = Path(__file__).resolve().parent.parent


async def _db_with_ballast(path, size_mib):
    db = Database(Settings(db_path=path))
    await db.start()
    await db.run(lambda c: (c.execute("CREATE TABLE ballast (b BLOB)"),
                            c.execute("INSERT INTO ballast VALUES (zeroblob(?))", (size_mib * MiB,))))
    return db


def _backups(path):
    d = os.path.join(os.path.dirname(path), "backups")
    return [n for n in os.listdir(d) if bk.BACKUP_NAME_RE.match(n) or n.endswith(".tmp")]


async def test_backup_rejected_before_allocation(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 17)
    memory_connects = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda t, *a, **k: (memory_connects.append(t),
                                                                 real(t, *a, **k))[1])
    tracemalloc.start()
    try:
        with pytest.raises(BackupTooLarge, match="backup limit is 16 MiB"):
            await db.run(lambda c: make_backup(c, db.data, max_bytes=16 * MiB, keep=5))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        monkeypatch.setattr(sqlite3, "connect", real)
        await db.close()
    assert memory_connects == []                     # no in-memory copy, no serialize/deserialize
    assert peak < MiB
    assert _backups(path) == []


async def test_backup_at_limit_accepted(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 1)
    try:
        size = await db.run(lambda c: c.execute("PRAGMA page_count").fetchone()[0]
                            * c.execute("PRAGMA page_size").fetchone()[0])
        name = await db.run(lambda c: make_backup(c, db.data, max_bytes=size, keep=5))
        assert name
    finally:
        await db.close()


async def test_premigration_backup_too_large_stops_startup(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 17)
    await db.close()
    v2 = Migration(2, "add_notes", ("CREATE TABLE notes (x INTEGER) STRICT",))
    db = Database(Settings(db_path=path, max_backup_bytes=16 * MiB), migrations=MIGRATIONS + (v2,))
    with pytest.raises(BackupError, match="backup limit"):
        await db.start()
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    c.close()


async def test_restore_rejected_before_any_read(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 1)
    name = await db.run(lambda c: make_backup(c, db.data, max_bytes=64 * MiB, keep=5))
    await db.close()
    src = os.path.join(os.path.dirname(path), "backups", name)
    reads = []
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: (reads.append(fd), real_read(fd, n))[1])
    tracemalloc.start()
    try:
        out = restore_backup(path, src, max_bytes=os.path.getsize(src) - 1, confirm=lambda q: True)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert out.code == 1 and "larger than" in out.message
    assert reads == [] and peak < MiB


async def test_verified_file_size_guard_before_read(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 1)
    name = await db.run(lambda c: make_backup(c, db.data, max_bytes=64 * MiB, keep=5))
    called = []
    monkeypatch.setattr(bk, "_read_back", lambda *a: called.append(1))
    try:
        with pytest.raises(BackupTooLarge):
            bk.read_verified_file(db.data.backups_fd, name, max_bytes=1024, max_version=1)
    finally:
        await db.close()
    assert called == []


async def test_stage_order_and_buffer_release(tmp_path):           # T-M1 + T-M2
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 8)
    stages, current = [], {}
    size = await db.run(lambda c: c.execute("PRAGMA page_count").fetchone()[0]
                        * c.execute("PRAGMA page_size").fetchone()[0])

    def hook(stage):
        stages.append(stage)
        current[stage] = tracemalloc.get_traced_memory()[0]
    tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        await db.run(lambda c: make_backup(c, db.data, max_bytes=64 * MiB, keep=5, hook=hook))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        await db.close()
    assert stages == ["A", "B", "B'", "C", "C'", "D", "E", "E'", "F"]
    assert current["B"] - baseline >= size                 # the serialized buffer exists at B
    assert current["C'"] - baseline < MiB                  # released before the read-back (D)
    assert current["E'"] - baseline < MiB                  # read-back buffer released
    assert peak - baseline <= 1.1 * size + MiB             # Python-tracked peak (SQLite's own copies: T-M3)


@pytest.mark.parametrize("stage", ["B", "D", "E"])
async def test_memoryerror_aborts_cleanly(tmp_path, stage):          # T-M5
    path = db_path_in(tmp_path)
    db = await _db_with_ballast(path, 1)

    def boom(s):
        if s == stage:
            raise MemoryError()
    try:
        before = await db.run(lambda c: c.execute("SELECT count(*) FROM ballast").fetchone()[0])
        with pytest.raises(MemoryError):
            await db.run(lambda c: make_backup(c, db.data, max_bytes=64 * MiB, keep=5, hook=boom))
        assert _backups(path) == []
        assert await db.run(lambda c: c.execute("SELECT count(*) FROM ballast").fetchone()[0]) == before
    finally:
        await db.close()


_RSS_SCRIPT = r"""
import asyncio, os, resource, sys
sys.path.insert(0, sys.argv[1])
from backend.config import Settings
from backend.storage.database import Database
from backend.storage.backup import make_backup, restore_backup
path, mode = sys.argv[2], sys.argv[3]
S = 64 * 2**20
rss = lambda: resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
async def build_and_backup():
    db = Database(Settings(db_path=path, max_backup_bytes=256 * 2**20)); await db.start()
    await db.run(lambda c: (c.execute("CREATE TABLE ballast (b BLOB)"),
                            c.execute("INSERT INTO ballast VALUES (zeroblob(?))", (S,))))
    size = await db.run(lambda c: c.execute("PRAGMA page_count").fetchone()[0] * c.execute("PRAGMA page_size").fetchone()[0])
    before = rss()
    name = await db.run(lambda c: make_backup(c, db.data, max_bytes=256 * 2**20, keep=5))
    after = rss()
    await db.close()
    return size, after - before, os.path.join(os.path.dirname(path), "backups", name)
if mode == "backup":
    size, delta, src = asyncio.run(build_and_backup())
    print(size, delta, src)
else:                                    # fresh process: ru_maxrss is a lifetime maximum
    src = sys.argv[4]
    size = os.path.getsize(src)
    before = rss()
    out = restore_backup(path, src, max_bytes=256 * 2**20, confirm=lambda q: True)
    assert out.code == 0, out.message
    print(size, rss() - before, src)
"""


def _rss_run(*args):
    done = subprocess.run([sys.executable, "-I", "-c", _RSS_SCRIPT, str(ROOT), *args],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    size, delta, src = done.stdout.split()
    return int(size), int(delta), src


@pytest.mark.skipif(sys.platform != "darwin", reason="ru_maxrss is in bytes on macOS")
def test_process_peak_rss(tmp_path):                                  # T-M3, T-M4
    path = db_path_in(tmp_path)
    size, delta, src = _rss_run(path, "backup")
    assert delta <= 3.5 * size + 64 * MiB, (delta / MiB, size / MiB)
    size, delta, _ = _rss_run(path, "restore", src)
    assert delta <= 2.5 * size + 64 * MiB, (delta / MiB, size / MiB)
