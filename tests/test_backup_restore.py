"""Backups and restore (design §4.5–§4.6, revisions 6–8)."""
import hashlib
import os
import re
import sqlite3

import pytest

from backend.config import Settings
from backend.secret_scanner import redact
from backend.storage import backup as bk
from backend.storage import repositories as repo
from backend.storage.backup import BACKUP_NAME_RE, BackupError, make_backup, restore_backup
from backend.storage.database import Database
from p1_support import db_path_in, mode

pytestmark = pytest.mark.anyio
YES = lambda q: True        # noqa: E731
NO = lambda q: False        # noqa: E731


def _turn(i):
    return repo.SavedTurn(redact(f"question {i}")[0], redact(f"answer {i}")[0], False, False,
                          "qwen3:4b", "stop", 1, 1, 10 + i, 11 + i)


async def _populated(path, conversations=2):
    db = Database(Settings(db_path=path))
    await db.start()
    for n in range(conversations):
        await db.run(repo.save_session, f"{n:032x}", None, False, f"conv {n}", [_turn(1), _turn(2)], 50)
    return db


async def _backup(db, **kw):
    return await db.run(lambda c: make_backup(c, db.data, max_bytes=kw.pop("max_bytes", 2**30),
                                              keep=kw.pop("keep", 5), **kw))


def _backups(path):
    d = os.path.join(os.path.dirname(path), "backups")
    return sorted(n for n in os.listdir(d) if BACKUP_NAME_RE.match(n))


def _count(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return c.execute("SELECT count(*) FROM conversations").fetchone()[0]
    finally:
        c.close()


# ------------------------------------------------------------------ backup
async def test_sqlite_never_opens_backup_files_by_path(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    db = await _populated(path)
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda target, *a, **k: (seen.append(target),
                                                                       real(target, *a, **k))[1])
    try:
        for _ in range(200):
            await _backup(db, keep=3)
    finally:
        monkeypatch.setattr(sqlite3, "connect", real)
        await db.close()
    assert set(seen) == {":memory:"}
    assert len(_backups(path)) == 3


async def test_published_bytes_match_serialize(tmp_path):
    path = db_path_in(tmp_path)
    db = await _populated(path)
    try:
        name = await _backup(db)
        expected = bytearray(await db.run(lambda c: _serialize(c)))
        bk.normalize_header(expected)
    finally:
        await db.close()
    with open(os.path.join(os.path.dirname(path), "backups", name), "rb") as f:
        assert hashlib.sha256(f.read()).hexdigest() == hashlib.sha256(expected).hexdigest()


def _serialize(c):
    mem = sqlite3.connect(":memory:")
    try:
        c.backup(mem)
        return mem.serialize()
    finally:
        mem.close()


async def test_modes_name_format_and_pruning(tmp_path):
    path = db_path_in(tmp_path)
    bdir = os.path.join(os.path.dirname(path), "backups")
    db = await _populated(path)
    try:
        with open(os.path.join(bdir, "keep-me.txt"), "w") as f:
            f.write("not a backup")
        for _ in range(5):
            await _backup(db, keep=3)
    finally:
        await db.close()
    names = _backups(path)
    assert len(names) == 3 and all(re.match(r"^jarvis-\d{8}T\d{6}\.\d{6}Z-v1-[0-9a-f]{8}\.db$", n)
                                   for n in names)
    assert all(mode(os.path.join(bdir, n)) == 0o600 for n in names)
    assert os.path.exists(os.path.join(bdir, "keep-me.txt"))
    assert not [n for n in os.listdir(bdir) if n.endswith(".tmp")]


async def test_same_second_backups_get_unique_names(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    db = await _populated(path)
    monkeypatch.setattr(bk, "_stamp", lambda: "20261124T000000.000000Z")
    try:
        a, b = await _backup(db), await _backup(db)
    finally:
        await db.close()
    assert a != b and len(_backups(path)) == 2


def _token_hex_sequence(monkeypatch, suffixes):
    real = bk.secrets.token_hex
    it = iter(suffixes)

    def fake(n):
        return next(it) if n == 4 else real(n)
    monkeypatch.setattr(bk.secrets, "token_hex", fake)


async def test_link_collision_retries_and_never_overwrites(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    bdir = os.path.join(os.path.dirname(path), "backups")
    db = await _populated(path)
    monkeypatch.setattr(bk, "_stamp", lambda: "20261124T000000.000000Z")
    taken = os.path.join(bdir, "jarvis-20261124T000000.000000Z-v1-aaaaaaaa.db")
    with open(taken, "wb") as f:
        f.write(b"existing")
    os.chmod(taken, 0o600)
    _token_hex_sequence(monkeypatch, ["aaaaaaaa", "bbbbbbbb"])
    try:
        name = await _backup(db)
        assert name.endswith("-bbbbbbbb.db")
        _token_hex_sequence(monkeypatch, ["aaaaaaaa"] * 5)
        with pytest.raises(BackupError, match="unique"):
            await _backup(db)
    finally:
        await db.close()
    with open(taken, "rb") as f:
        assert f.read() == b"existing"
    assert not [n for n in os.listdir(bdir) if n.endswith(".tmp")]


async def test_swapped_temp_detected_other_file_kept(tmp_path):
    path = db_path_in(tmp_path)
    bdir = os.path.join(os.path.dirname(path), "backups")
    db = await _populated(path)

    def swap(stage):
        if stage == "E'":
            tmp = [n for n in os.listdir(bdir) if n.endswith(".tmp")][0]
            other = os.path.join(bdir, "intruder")
            with open(other, "wb") as f:
                f.write(b"intruder")
            os.replace(other, os.path.join(bdir, tmp))
    try:
        with pytest.raises(BackupError, match="replaced"):
            await _backup(db, hook=swap)
    finally:
        await db.close()
    assert _backups(path) == []
    leftovers = [n for n in os.listdir(bdir) if n.endswith(".tmp")]
    assert len(leftovers) == 1                                  # the intruder was not deleted
    with open(os.path.join(bdir, leftovers[0]), "rb") as f:
        assert f.read() == b"intruder"


async def test_flipped_byte_detected(tmp_path):
    path = db_path_in(tmp_path)
    bdir = os.path.join(os.path.dirname(path), "backups")
    db = await _populated(path)

    def flip(stage):
        if stage == "C'":
            tmp = [n for n in os.listdir(bdir) if n.endswith(".tmp")][0]
            with open(os.path.join(bdir, tmp), "r+b") as f:
                f.seek(4096 + 200)
                b = f.read(1)
                f.seek(4096 + 200)
                f.write(bytes([b[0] ^ 0xFF]))
    try:
        with pytest.raises(BackupError, match="read-back"):
            await _backup(db, hook=flip)
    finally:
        await db.close()
    assert _backups(path) == [] and not [n for n in os.listdir(bdir) if n.endswith(".tmp")]


@pytest.mark.parametrize("ours_on_cleanup", [True, False])
async def test_hijacked_final_name(tmp_path, monkeypatch, ours_on_cleanup):
    path = db_path_in(tmp_path)
    db = await _populated(path)
    real = bk.name_has_identity
    calls = {"published": 0}

    def fake(dir_fd, name, ident):
        if name.startswith("jarvis-"):
            calls["published"] += 1
            if calls["published"] == 1:
                return False                                     # the post-link check fails
            return ours_on_cleanup and real(dir_fd, name, ident)
        return real(dir_fd, name, ident)
    monkeypatch.setattr(bk, "name_has_identity", fake)
    try:
        with pytest.raises(BackupError, match="not the verified file"):
            await _backup(db)
    finally:
        await db.close()
    assert (len(_backups(path)) == 0) == ours_on_cleanup        # removed only when still ours


async def test_stale_temp_removed_and_multi_link_backup_not_pruned(tmp_path, jarvis_logs):
    path = db_path_in(tmp_path)
    bdir = os.path.join(os.path.dirname(path), "backups")
    stale = os.path.join(bdir, ".jarvis-" + "0" * 32 + ".tmp")
    db = await _populated(path)
    try:
        with open(stale, "wb"):
            pass
        first = await _backup(db, keep=1)
        assert not os.path.exists(stale)
        os.link(os.path.join(bdir, first), os.path.join(tmp_path, "alias.db"))
        await _backup(db, keep=1)
    finally:
        await db.close()
    assert first in _backups(path)
    assert "extra hard links; not pruned" in jarvis_logs.text


# ------------------------------------------------------------------ restore
async def _db_and_backup(path, conversations=2):
    db = await _populated(path, conversations)
    name = await _backup(db)
    await db.close()
    return os.path.join(os.path.dirname(path), "backups", name)


async def test_restore_round_trip(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path, conversations=2)
    db = await _populated(path, conversations=0)
    await db.run(repo.save_session, "f" * 32, None, False, "after backup", [_turn(9)], 99)
    await db.close()
    assert _count(path) == 3
    out = restore_backup(path, src, max_bytes=2**30, confirm=YES)
    assert out.code == 0, out.message
    assert _count(path) == 2 and mode(path) == 0o600
    assert mode(out.pre_restore_dir) == 0o700
    assert os.path.exists(os.path.join(out.pre_restore_dir, "jarvis.db"))
    db = Database(Settings(db_path=path))
    await db.start()
    assert await db.run(lambda c: c.execute("PRAGMA journal_mode").fetchone()[0]) == "wal"
    await db.close()


async def test_restore_refused_while_running(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)
    db = Database(Settings(db_path=path))
    await db.start()
    try:
        out = restore_backup(path, src, max_bytes=2**30, confirm=YES)
        assert out.code == 1 and "stop it first" in out.message
    finally:
        await db.close()


async def test_restore_cancelled_changes_nothing(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)
    before = _read(path)
    out = restore_backup(path, src, max_bytes=2**30, confirm=NO)
    assert out.code == 1 and "cancelled" in out.message
    assert _read(path) == before
    assert not [n for n in os.listdir(os.path.dirname(path)) if n.endswith(".tmp")]


def _read(p):
    with open(p, "rb") as f:
        return f.read()


def _write(p, data):
    with open(p, "wb") as f:
        f.write(data)
    os.chmod(p, 0o600)


@pytest.mark.parametrize("problem", ["corrupt", "foreign", "newer", "symlink", "hardlink", "wal",
                                     "too_large"])
async def test_restore_refusals(tmp_path, problem):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)
    data = bytearray(_read(src))
    bad = os.path.join(tmp_path, "bad.db")
    max_bytes = 2**30
    if problem == "corrupt":
        data[4096] = 0xFF                                    # invalid b-tree page type on page 2
        _write(bad, data)
    elif problem == "foreign":
        data[68:72] = (7).to_bytes(4, "big")
        _write(bad, data)
    elif problem == "newer":
        data[60:64] = (99).to_bytes(4, "big")
        _write(bad, data)
    elif problem == "symlink":
        os.symlink(src, bad)
    elif problem == "hardlink":
        os.link(src, bad)
    elif problem == "wal":
        _write(bad, data)
        _write(bad + "-wal", b"")
    elif problem == "too_large":
        _write(bad, data)
        max_bytes = len(data) - 1
    before = _read(path)
    out = restore_backup(path, bad, max_bytes=max_bytes, confirm=YES)
    assert out.code == 1, out.message
    assert _read(path) == before


async def test_restore_detects_source_change_during_copy(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)

    def grow(stage):
        if stage == "R1":
            with open(src, "ab") as f:
                f.write(b"x")
    out = bk.restore_backup(path, src, max_bytes=2**30, confirm=YES, hook=grow)
    assert out.code == 1 and "changed" in out.message


async def test_rollback_restores_originals(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)
    ident = os.lstat(path).st_ino

    def fail(stage):
        if stage == "before-publish":
            raise OSError("injected")
    out = bk.restore_backup(path, src, max_bytes=2**30, confirm=YES, hook=fail)
    assert out.code == 1 and "original files restored" in out.message
    assert os.lstat(path).st_ino == ident


async def test_rollback_never_overwrites_new_file(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)

    def intrude(stage):
        if stage == "before-publish":
            _write(path, b"created meanwhile")
    out = bk.restore_backup(path, src, max_bytes=2**30, confirm=YES, hook=intrude)
    assert out.code == 2 and "rollback incomplete" in out.message
    assert _read(path) == b"created meanwhile"
    assert os.path.exists(os.path.join(out.pre_restore_dir, "jarvis.db"))


async def test_rollback_skips_replaced_pre_restore_copy(tmp_path):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)
    state = {}

    def tamper(stage):
        if stage.startswith("moved:jarvis.db") and stage == "moved:jarvis.db":
            pre = [d for d in os.listdir(os.path.join(os.path.dirname(path), "backups"))
                   if d.startswith("pre-restore-")][0]
            state["pre"] = os.path.join(os.path.dirname(path), "backups", pre)
        if stage == "before-publish":
            other = os.path.join(state["pre"], "x")
            _write(other, b"replacement")
            os.replace(other, os.path.join(state["pre"], "jarvis.db"))
            raise OSError("injected")
    out = bk.restore_backup(path, src, max_bytes=2**30, confirm=YES, hook=tamper)
    assert out.code == 2
    assert not os.path.exists(path)                              # nothing moved back over it
    assert _read(os.path.join(state["pre"], "jarvis.db")) == b"replacement"


async def test_restore_never_renames(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)

    def forbidden(*a, **k):
        raise AssertionError("rename/replace used")
    monkeypatch.setattr(os, "rename", forbidden)
    monkeypatch.setattr(os, "replace", forbidden)
    assert restore_backup(path, src, max_bytes=2**30, confirm=YES).code == 0


async def test_post_restore_check_failure_reports_restored(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    src = await _db_and_backup(path)

    def fail(*a, **k):
        raise BackupError("simulated")
    monkeypatch.setattr(bk, "read_verified_file", fail)
    out = restore_backup(path, src, max_bytes=2**30, confirm=YES)
    assert out.code == 3 and out.message.startswith("Restored;")
    assert _count(path) == 2
