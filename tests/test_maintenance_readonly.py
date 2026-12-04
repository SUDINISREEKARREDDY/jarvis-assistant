"""--check-db changes nothing (V8, O3); maintenance commands never migrate or create (V6); V2."""
import asyncio
import functools
import io
import os
import sqlite3
import subprocess
import sys

import pytest

from backend.config import Settings
from backend.storage import backup as bk
from backend.storage import commands
from backend.storage.database import Database
from backend.storage.files import StorageStartupError
from backend.storage.migrations import MIGRATIONS, Migration
from p1_support import db_path_in
from s5_support import (MARKER, YES, backups_dir, build, data_dir, read, run_cli, sha, snapshot,
                        start_and_count, write)

V2 = Migration(2, "add_notes", ("CREATE TABLE notes (x INTEGER) STRICT",))


def _check(path):
    """--check-db, asserting that the whole folder tree around data/ is unchanged."""
    root = os.path.dirname(data_dir(path))
    before, out = snapshot(root), io.StringIO()
    code = commands.check_db(Settings(db_path=path), out)
    assert snapshot(root) == before
    return code, out.getvalue()


# ------------------------------------------------------------------ --check-db
def test_no_data_folder(tmp_path):
    path = db_path_in(tmp_path)
    code, out = _check(path)
    assert code == 0 and "no data folder yet" in out and "backups: 0" in out
    assert not os.path.exists(data_dir(path))


def test_data_folder_without_backups(tmp_path):
    path = db_path_in(tmp_path)
    os.makedirs(data_dir(path), mode=0o700)
    code, out = _check(path)
    assert code == 0 and "no database yet" in out and "backups: 0" in out
    assert "fresh database: allowed" in out
    assert os.listdir(data_dir(path)) == []                       # no lock file, no backups folder


def test_database_with_backups_and_no_lock_file(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    os.unlink(path + ".lock")
    code, out = _check(path)
    assert code == 0 and "integrity: ok" in out and "pending migrations: 0" in out
    assert "backups: 1" in out and "pre-restore folders: 0" in out and "problem" not in out
    assert not os.path.exists(path + ".lock")


def test_loose_permissions_are_reported_not_fixed(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    for p, m in ((path, 0o644), (data_dir(path), 0o755), (backups_dir(path), 0o750), (src, 0o640)):
        os.chmod(p, m)
    code, out = _check(path)
    assert code == 1 and "integrity: ok" in out
    for text in ("data/jarvis.db has permissions 644, expected 600",
                 "data directory has permissions 755, expected 700",
                 "data/backups has permissions 750, expected 700", "has permissions 640, expected 600"):
        assert text in out


def test_links_are_reported_not_followed(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    os.link(src, os.path.join(tmp_path, "alias.db"))
    os.symlink(src, path + "-journal")
    code, out = _check(path)
    assert code == 1
    assert "has more than one hard link" in out and "data/jarvis.db-journal is a symbolic link" in out


def test_symlinked_folders_are_reported(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    os.rename(backups_dir(path), os.path.join(tmp_path, "b"))
    os.symlink(os.path.join(tmp_path, "b"), backups_dir(path))
    code, out = _check(path)
    assert code == 1 and "data/backups is a symbolic link" in out
    other = db_path_in(tmp_path, "link")
    os.symlink(data_dir(path), data_dir(other))
    code, out = _check(other)
    assert code == 1 and "symbolic link" in out


def test_wrong_owner_is_reported(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    build(path)
    real = os.geteuid()
    monkeypatch.setattr(commands.acl, "check_acls", lambda *a, **k: [])
    monkeypatch.setattr("backend.storage.files.check_ancestors", lambda p: None)
    monkeypatch.setattr(os, "geteuid", lambda: real + 12345)
    code, out = _check(path)
    assert code == 1 and "data/jarvis.db is owned by another user" in out


def test_marker_temp_journal_and_pre_restore_are_reported(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    temp = ".jarvis-restore-" + "0" * 32 + ".tmp"
    write(os.path.join(data_dir(path), temp), b"x")
    write(path + "-journal", b"\0")
    os.mkdir(os.path.join(backups_dir(path), "pre-restore-20261124T000000.000000Z-aaaaaaaa"), 0o700)
    code, out = _check(path)
    assert code == 0                                              # notes, not problems
    assert temp in out and "rollback journal exists" in out and "pre-restore folders: 1" in out
    write(os.path.join(data_dir(path), MARKER), b"{}")
    code, out = _check(path)
    assert code == 1 and "run python -m backend --recover-restore" in out


def test_missing_database_with_backups_is_a_problem(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    os.unlink(path)
    code, out = _check(path)
    assert code == 1 and "1 backup(s)" in out and "--init-new-db" in out


_HOLD = ("import fcntl, os, sys\nfd = os.open(sys.argv[1], os.O_RDWR)\n"
         "fcntl.flock(fd, fcntl.LOCK_EX)\nprint('held', flush=True)\nsys.stdin.read()\n")


def test_running_jarvis_labels_the_results(tmp_path):                                  # O3
    path = db_path_in(tmp_path)
    build(path)
    holder = subprocess.Popen([sys.executable, "-I", "-c", _HOLD, path + ".lock"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "held\n"
        code, out = _check(path)
        assert code == 0 and "JARVIS appears to be running; results may be unreliable" in out
        assert "integrity: ok" in out                             # still printed
    finally:
        holder.communicate("")                                    # closing stdin ends it
    assert "appears to be running" not in _check(path)[1]


def test_check_db_uses_no_writing_calls(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    build(path)

    def forbidden(*a, **k):
        raise AssertionError("a write was attempted")
    for name in ("mkdir", "fchmod", "chmod", "unlink", "link", "rename", "replace", "write", "ftruncate"):
        monkeypatch.setattr(os, name, forbidden)
    real, flags = os.open, []
    monkeypatch.setattr(os, "open", lambda p, f, *a, **k: (flags.append(f), real(p, f, *a, **k))[1])
    out = io.StringIO()
    monkeypatch.setattr(commands.acl, "check_acls", lambda *a, **k: [])      # subprocess needs os.open/pipes
    assert commands.check_db(Settings(db_path=path), out) == 0
    assert flags and not any(f & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC) for f in flags)
    assert all(f & os.O_NOFOLLOW for f in flags)


# ------------------------------------------------------------------ maintenance mode (V6)
def _user_version(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


async def _open(path, **kw):
    db = Database(Settings(db_path=path), **kw)
    await db.start()
    try:
        return db.user_version, db.user_version != len(db.migrations)
    finally:
        await db.close()


def test_maintenance_mode_never_migrates_or_backs_up(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    before = os.listdir(backups_dir(path))
    newer = MIGRATIONS + (V2,)
    assert asyncio.run(_open(path, migrations=newer, maintenance=True,
                             backup=lambda d: pytest.fail("no backup in maintenance mode"))) == (1, True)
    assert _user_version(path) == 1 and os.listdir(backups_dir(path)) == before
    assert asyncio.run(_open(path, migrations=newer)) == (2, False)          # normal startup still migrates


@pytest.mark.parametrize("state", ["nothing", "data only", "no backups folder", "no database", "empty file"])
def test_maintenance_mode_never_creates_anything(tmp_path, state):
    path = db_path_in(tmp_path)
    if state == "data only":
        os.makedirs(data_dir(path), mode=0o700)
    elif state == "no backups folder":
        build(path)
        os.rename(backups_dir(path), os.path.join(tmp_path, "moved"))
    elif state in ("no database", "empty file"):
        os.makedirs(backups_dir(path), mode=0o700)
        if state == "empty file":
            write(path, b"")
    names = sorted(snapshot(os.path.dirname(data_dir(path))))
    with pytest.raises(StorageStartupError, match="no database found"):
        asyncio.run(_open(path, maintenance=True))
    for command in (commands.backup_db, lambda s, out: commands.repair_incomplete(s, YES, out)):
        out = io.StringIO()
        assert command(Settings(db_path=path), out) == 1 and "no database found" in out.getvalue()
    after = sorted(snapshot(os.path.dirname(data_dir(path))))
    assert [n for n in after if not n.endswith(".lock")] == [n for n in names if not n.endswith(".lock")]


def test_backup_db_copies_a_database_with_pending_migrations(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    build(path)
    monkeypatch.setattr(commands, "Database", functools.partial(Database, migrations=MIGRATIONS + (V2,)))
    out = io.StringIO()
    assert commands.backup_db(Settings(db_path=path), out) == 0
    assert _user_version(path) == 1 and len(os.listdir(backups_dir(path))) == 2


def test_repair_refuses_pending_migrations(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    build(path)
    before = sha(path), os.listdir(backups_dir(path))
    monkeypatch.setattr(commands, "Database", functools.partial(Database, migrations=MIGRATIONS + (V2,)))
    out = io.StringIO()
    assert commands.repair_incomplete(Settings(db_path=path), YES, out) == 1
    assert "at version 1, but this JARVIS uses version 2" in out.getvalue()
    assert _user_version(path) == 1 and (sha(path), os.listdir(backups_dir(path))) == before


# ------------------------------------------------------------------ V2: the verified file is the published one
def _unanswered(path):
    c = sqlite3.connect(path, isolation_level=None)
    c.execute("INSERT INTO messages (conversation_id, role, content, created_at) VALUES (?, 'user', 'q', 99)",
              ("a" * 32,))
    c.close()


def test_make_backup_returns_name_and_identity(tmp_path):
    path = db_path_in(tmp_path)

    async def go():
        db = Database(Settings(db_path=path))
        await db.start()
        try:
            return await db.run(lambda c: bk.make_backup(c, db.data, max_bytes=2**30, keep=5))
        finally:
            await db.close()
    made = asyncio.run(go())
    st = os.lstat(os.path.join(backups_dir(path), made))
    assert bk.BACKUP_NAME_RE.match(made) and made.identity == (st.st_dev, st.st_ino)


def test_repair_refuses_a_swapped_backup(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    build(path)
    _unanswered(path)
    real = bk.make_backup

    def swapped(*a, **k):
        made = real(*a, **k)
        p = os.path.join(backups_dir(path), made)
        content = read(p)
        os.rename(p, os.path.join(tmp_path, "the-real-one.db"))
        write(p, content)                                         # same name and bytes, different file
        return made
    monkeypatch.setattr(bk, "make_backup", swapped)
    out = io.StringIO()
    assert commands.repair_incomplete(Settings(db_path=path), YES, out) == 1
    assert "refused: backup failed" in out.getvalue() and "changed" in out.getvalue()
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    assert c.execute("SELECT count(*) FROM messages WHERE content = 'q'").fetchone()[0] == 1
    c.close()
    monkeypatch.setattr(bk, "make_backup", real)
    out = io.StringIO()
    assert commands.repair_incomplete(Settings(db_path=path), YES, out) == 0


# ------------------------------------------------------------------ one end-to-end CLI pass
def test_cli_check_restore_and_start(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    done = run_cli(path, "--restore-backup", src, "--yes")
    assert done.returncode == 0 and src in done.stdout and "local time" in done.stdout
    done = run_cli(path, "--check-db")
    assert done.returncode == 0 and "pre-restore folders: 1" in done.stdout, done.stdout
    assert start_and_count(path) == 1
