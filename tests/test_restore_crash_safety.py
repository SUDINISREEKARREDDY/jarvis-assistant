"""Interrupted restores: crash, signal and exception at every stage, and --recover-restore (S5, G1)."""
import io
import json
import os
import signal

import pytest

from backend.config import Settings
from backend.storage import backup as bk
from backend.storage import commands
from backend.storage import restore_marker as rm
from backend.storage.backup import recover_restore, restore_backup
from backend.storage.files import SIDECAR_SUFFIXES, StorageStartupError
from p1_support import db_path_in, mode, other_process_can_lock
from s5_support import (MARKER, NO, YES, backups_dir, build, data_dir, db_files, ident, pre_dirs, read,
                        run_cli, run_with_hook, sha, snapshot, start_and_count, temps, write)

NAMES = ("jarvis.db", "jarvis.db-wal", "jarvis.db-shm", "jarvis.db-journal")
BEFORE_COMMIT = (["marker-written", "pre-restore-created"]
                 + [f"{step}:{name}" for name in NAMES for step in ("linked", "moved")]
                 + ["before-publish", "published"])
AFTER_COMMIT = ["after-publish", "temp-removed", "marker-removed"]
# "published" is the link before the folder fsync. After a process crash the link is there, so
# recovery finishes the restore; an exception at the same point still rolls back.
CRASH_COMMITTED = ["published"] + AFTER_COMMIT


def _restore(path, src, hook=None, **kw):
    return restore_backup(path, src, max_bytes=2**30, confirm=YES, hook=hook, **kw)


def _recover(path, hook=None, confirm=YES, **kw):
    return recover_restore(path, max_bytes=2**30, confirm=confirm, hook=hook, **kw)


def _raise_at(stage, exc):
    def hook(s):
        if s == stage:
            raise exc
    return hook


def _assert_clean(path):
    assert not os.path.lexists(os.path.join(data_dir(path), MARKER))
    assert temps(path) == []


def _assert_original(path, before):
    assert db_files(path) == before                              # same inodes, same bytes
    assert all(os.lstat(os.path.join(data_dir(path), n)).st_nlink == 1 for n in before)
    for folder in pre_dirs(path):
        assert os.listdir(folder) == []
    _assert_clean(path)


def _assert_restored(path, src, before):
    assert sha(path) == sha(src) and os.lstat(path).st_nlink == 1 and mode(path) == 0o600
    assert list(db_files(path)) == ["jarvis.db"]                 # no old sidecar next to it
    (folder,) = pre_dirs(path)
    assert db_files(os.path.join(folder, "jarvis.db")) == before
    _assert_clean(path)


def _assert_everything_refuses(path, src):
    """Only --recover-restore may act, and no refusal changes anything."""
    before = snapshot(data_dir(path))
    with pytest.raises(StorageStartupError, match="--recover-restore"):
        start_and_count(path)
    settings = Settings(db_path=path)
    for command in (lambda out: commands.check_db(settings, out),
                    lambda out: commands.backup_db(settings, out),
                    lambda out: commands.repair_incomplete(settings, YES, out),
                    lambda out: commands.restore_db(settings, src, YES, out),
                    lambda out: commands.init_new_db(settings, YES, out)):
        out = io.StringIO()
        assert command(out) == 1
        assert "--recover-restore" in out.getvalue(), out.getvalue()
    assert snapshot(data_dir(path)) == before


# ------------------------------------------------------------------ crashes (os._exit)
@pytest.mark.parametrize("stage", BEFORE_COMMIT + AFTER_COMMIT)
def test_crash_at_every_stage_is_recoverable(tmp_path, stage):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=SIDECAR_SUFFIXES)
    before, src_before = db_files(path), (ident(src), sha(src))
    done = run_with_hook("restore", path, src, stage)
    assert done.returncode == 9, done.stderr
    if stage == "marker-removed":                                # finished: nothing left to recover
        _assert_restored(path, src, before)
        assert _recover(path).message == "no interrupted restore found"
        assert start_and_count(path) == 1
        return
    assert mode(os.path.join(data_dir(path), MARKER)) == 0o600
    _assert_everything_refuses(path, src)
    out = _recover(path)
    assert out.code == 0, out.message
    if stage in CRASH_COMMITTED:
        assert "restore completed" in out.message
        _assert_restored(path, src, before)
    else:
        assert "rolled back" in out.message
        _assert_original(path, before)
    assert (ident(src), sha(src)) == src_before
    settled = snapshot(data_dir(path))
    assert _recover(path).code == 0 and snapshot(data_dir(path)) == settled      # idempotent
    assert start_and_count(path) == (1 if stage in CRASH_COMMITTED else 2)


_RECOVERY_CRASHES = (
    [("before-publish", s) for s in ["linked:jarvis.db-journal", "rolled-back:jarvis.db-wal",
                                     "linked:jarvis.db", "rolled-back:jarvis.db", "temp-removed",
                                     "marker-removed"]]
    + [("linked:jarvis.db", "rolled-back:jarvis.db"), ("marker-written", "temp-removed")]
    + [("after-publish", s) for s in ["temp-removed", "marker-removed"]])


@pytest.mark.parametrize("crash,recovery_crash", _RECOVERY_CRASHES)
def test_recovery_survives_its_own_crash(tmp_path, crash, recovery_crash):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=SIDECAR_SUFFIXES)
    before = db_files(path)
    assert run_with_hook("restore", path, src, crash).returncode == 9
    assert run_with_hook("recover", path, "-", recovery_crash).returncode == 9
    if recovery_crash != "marker-removed":
        _assert_everything_refuses(path, src)
    assert _recover(path).code == 0
    if crash == "after-publish":
        _assert_restored(path, src, before)
    else:
        _assert_original(path, before)
    assert start_and_count(path) == (1 if crash == "after-publish" else 2)


def test_crash_keeps_rows_that_are_only_in_the_wal(tmp_path):
    """The original set includes a real WAL left by an earlier JARVIS crash."""
    path = db_path_in(tmp_path)
    src = build(path)
    import subprocess
    import sys
    code = ("import os, sqlite3, sys\n"
            "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "c.execute('PRAGMA journal_mode = WAL')\n"
            "c.execute(\"INSERT INTO conversations VALUES (?, 'only in wal', 1, 1)\", ('e' * 32,))\n"
            "os._exit(0)\n")
    subprocess.run([sys.executable, "-I", "-c", code, path], check=True, timeout=30)
    assert os.path.getsize(path + "-wal") > 0
    for s in SIDECAR_SUFFIXES:
        if os.path.exists(path + s):
            os.chmod(path + s, 0o600)
    before = db_files(path)
    assert run_with_hook("restore", path, src, "moved:jarvis.db").returncode == 9
    assert not os.path.exists(path) and os.path.exists(path + "-wal")        # the dangerous state
    _assert_everything_refuses(path, src)
    assert _recover(path).code == 0
    _assert_original(path, before)
    assert start_and_count(path) == 3


def test_crash_when_there_was_no_database(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    os.unlink(path)
    assert run_with_hook("restore", path, src, "before-publish").returncode == 9
    out = _recover(path)
    assert out.code == 0 and "no database before the restore" in out.message
    assert not os.path.exists(path)
    _assert_clean(path)
    assert _restore(path, src).code == 0 and start_and_count(path) == 1


def test_recover_cli(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-wal",))
    before = db_files(path)
    assert run_with_hook("restore", path, src, "before-publish").returncode == 9
    crashed = snapshot(data_dir(path))
    no = run_cli(path, "--recover-restore")                       # stdin is not a TTY
    assert no.returncode == 1 and "cancelled; nothing changed" in no.stdout
    assert snapshot(data_dir(path)) == crashed
    yes = run_cli(path, "--recover-restore", "--yes")
    assert yes.returncode == 0 and "put the original files back" in yes.stdout, yes.stdout + yes.stderr
    assert pre_dirs(path)[0] in yes.stdout
    _assert_original(path, before)
    again = run_cli(path, "--recover-restore", "--yes")
    assert again.returncode == 0 and "no interrupted restore found" in again.stdout


def test_recover_without_marker_changes_nothing(tmp_path):
    path = db_path_in(tmp_path)
    assert _recover(path).code == 0 and not os.path.exists(data_dir(path))   # no folder created
    os.makedirs(data_dir(path), mode=0o755)
    os.chmod(data_dir(path), 0o755)
    before = snapshot(data_dir(path))
    assert _recover(path).code == 0 and snapshot(data_dir(path)) == before


def test_recover_refused_while_the_lock_is_held(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    assert run_with_hook("restore", path, src, "before-publish").returncode == 9
    data = bk.DataDir(path).open()
    lock = bk.InstanceLock()
    lock.acquire(data.fd, "jarvis.db.lock")
    before = snapshot(data_dir(path))
    try:
        out = _recover(path)
    finally:
        lock.release()
        data.close()
    assert out.code == 1 and "stop it first" in out.message and snapshot(data_dir(path)) == before


# ------------------------------------------------------------------ exceptions and signals
@pytest.mark.parametrize("exc", [KeyboardInterrupt, MemoryError, SystemExit])
@pytest.mark.parametrize("stage", BEFORE_COMMIT + AFTER_COMMIT)
def test_any_exception_rolls_back_or_keeps_the_marker(tmp_path, stage, exc):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=SIDECAR_SUFFIXES)
    before, said = db_files(path), []
    with pytest.raises(exc):
        _restore(path, src, _raise_at(stage, exc()), report=said.append)
    assert len(said) == 1
    if stage != "marker-written":                                # the folder exists: always named
        assert pre_dirs(path)[0] in said[0]
    if stage in AFTER_COMMIT:                                    # committed: never undone
        assert said[0].startswith("Restored; interrupted during cleanup")
        if stage != "marker-removed":
            assert "--recover-restore" in said[0]
            assert _recover(path).code == 0
        _assert_restored(path, src, before)
        assert start_and_count(path) == 1
    else:
        _assert_original(path, before)
        assert start_and_count(path) == 2
    assert other_process_can_lock(path + ".lock")


@pytest.mark.parametrize("stage", BEFORE_COMMIT)
def test_oserror_before_commit_restores_everything(tmp_path, stage):
    """Includes a failure between link and unlink, which the old rollback missed."""
    path = db_path_in(tmp_path)
    src = build(path, sidecars=SIDECAR_SUFFIXES)
    before = db_files(path)
    out = _restore(path, src, _raise_at(stage, OSError("injected")))
    assert out.code == 1, out.message
    if stage != "marker-written":
        assert "original files restored" in out.message and pre_dirs(path)[0] in out.message
    _assert_original(path, before)


@pytest.mark.parametrize("signame", ["SIGINT", "SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("stage", ["marker-written", "moved:jarvis.db", "published"])
def test_signal_in_the_window_is_held_until_after_the_commit(tmp_path, signame, stage):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-wal",))
    before = db_files(path)
    done = run_with_hook("restore", path, src, stage, signame)
    assert "restored backup (version 1)" in done.stdout and pre_dirs(path)[0] in done.stdout
    if signame == "SIGINT":
        assert "KeyboardInterrupt" in done.stderr and done.returncode != 0
    else:
        assert done.returncode == -getattr(signal, signame)      # default action, after the report
    _assert_restored(path, src, before)
    assert start_and_count(path) == 1


def test_signal_mask_is_put_back(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
    seen = []
    _restore(path, src, lambda s: seen.append((s, signal.pthread_sigmask(signal.SIG_BLOCK, set()))))
    held = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    assert all(held <= m for s, m in seen if s in ("marker-written", "after-publish", "marker-removed"))
    assert all(m == before for s, m in seen if s in ("R1", "R2", "R4"))       # Ctrl-C works while copying
    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == before


def test_interrupt_before_the_window_leaves_nothing(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    before = db_files(path)
    with pytest.raises(KeyboardInterrupt):
        _restore(path, src, _raise_at("R2", KeyboardInterrupt()))
    assert pre_dirs(path) == []
    _assert_original(path, before)


# ------------------------------------------------------------------ incomplete rollback and cleanup
def test_incomplete_rollback_keeps_marker_and_temp_then_recovers(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-wal",))
    before, said = db_files(path), []

    def intrude(stage):
        if stage == "before-publish":
            write(path, b"created meanwhile")
    out = _restore(path, src, intrude, report=lambda t: said.append((t, other_process_can_lock(path + ".lock"))))
    assert out.code == 2 and "rollback incomplete: jarvis.db" in out.message
    assert said == [(out.message, False)]                        # V3: printed while the lock was held
    assert len(temps(path)) == 1 and os.path.exists(os.path.join(data_dir(path), MARKER))
    assert read(path) == b"created meanwhile"
    stuck = snapshot(data_dir(path))
    refused = _recover(path)
    assert refused.code == 2 and "data/jarvis.db is a file the restore did not record" in refused.message
    assert os.path.join(pre_dirs(path)[0], "jarvis.db") in refused.message
    assert snapshot(data_dir(path)) == stuck
    os.unlink(path)                                              # the user moves the new file away
    assert _recover(path).code == 0
    _assert_original(path, before)


def test_interrupted_incomplete_rollback_reports_and_reraises(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    said = []

    def intrude(stage):
        if stage == "before-publish":
            write(path, b"created meanwhile")
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        _restore(path, src, intrude, report=said.append)
    assert "rollback incomplete" in said[0] and pre_dirs(path)[0] in said[0]
    assert os.path.exists(os.path.join(data_dir(path), MARKER)) and len(temps(path)) == 1
    assert read(path) == b"created meanwhile"


@pytest.mark.parametrize("suffix", SIDECAR_SUFFIXES)
def test_sidecar_that_appears_before_the_commit_rolls_back(tmp_path, suffix):       # V5, G2
    path = db_path_in(tmp_path)
    src = build(path)
    before = db_files(path)

    def intrude(stage):
        if stage == "before-publish":
            write(path + suffix, b"new sidecar")
    out = _restore(path, src, intrude)
    assert out.code == 1 and f"jarvis.db{suffix} appeared in data/" in out.message
    assert read(path + suffix) == b"new sidecar"                 # never deleted or moved
    os.unlink(path + suffix)
    _assert_original(path, before)


def test_stale_journal_is_moved_aside(tmp_path):                                      # G2
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-journal",))
    before = db_files(path)
    out = _restore(path, src)
    assert out.code == 0, out.message
    _assert_restored(path, src, before)
    assert start_and_count(path) == 1


@pytest.mark.parametrize("suffix", SIDECAR_SUFFIXES)
def test_source_with_any_sidecar_is_refused(tmp_path, suffix):                        # G2
    path = db_path_in(tmp_path)
    src = build(path)
    write(src + suffix, b"")
    before = snapshot(data_dir(path))
    out = _restore(path, src)
    assert out.code == 1 and f"{suffix} file next to it" in out.message
    assert snapshot(data_dir(path)) == before


def test_unsafe_current_file_is_refused_before_anything_changes(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    os.symlink(src, path + "-journal")
    out = _restore(path, src)
    assert out.code == 1 and "nothing changed" in out.message and pre_dirs(path) == []
    assert os.path.islink(path + "-journal")
    _assert_clean(path)


def test_temp_that_cannot_be_removed_keeps_the_marker(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    src = build(path)
    before = db_files(path)
    real = os.unlink

    def fail(name, *a, **k):
        if str(name).startswith(".jarvis-restore-"):
            raise PermissionError("injected")
        return real(name, *a, **k)
    monkeypatch.setattr(os, "unlink", fail)
    out = _restore(path, src)
    assert out.code == 3 and "--recover-restore" in out.message and len(temps(path)) == 1
    stuck = _recover(path)
    assert stuck.code == 1 and "not finished" in stuck.message   # failed safely: can be repeated
    monkeypatch.setattr(os, "unlink", real)
    assert _recover(path).code == 0
    _assert_restored(path, src, before)


def test_marker_that_cannot_be_removed_is_reported(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    src = build(path)
    real = os.unlink

    def fail(name, *a, **k):
        if name == MARKER:
            raise PermissionError("injected")
        return real(name, *a, **k)
    monkeypatch.setattr(os, "unlink", fail)
    out = _restore(path, src)
    assert out.code == 3 and "--recover-restore" in out.message
    monkeypatch.setattr(os, "unlink", real)
    assert _recover(path).code == 0 and start_and_count(path) == 1


def test_post_restore_check_uses_the_configured_limit(tmp_path, monkeypatch):          # V5
    path = db_path_in(tmp_path)
    src = build(path)
    seen = []
    real = bk.read_verified_file
    monkeypatch.setattr(bk, "read_verified_file", lambda *a, **k: (seen.append(k), real(*a, **k))[1])
    assert restore_backup(path, src, max_bytes=20 * 2**20, confirm=YES).code == 0
    assert [k["max_bytes"] for k in seen] == [20 * 2**20]


def test_failed_post_check_after_recovery_needs_attention(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    src = build(path)
    before = db_files(path)
    assert run_with_hook("restore", path, src, "after-publish").returncode == 9

    def fail(*a, **k):
        raise bk.BackupError("simulated")
    monkeypatch.setattr(bk, "read_verified_file", fail)
    out = _recover(path)
    assert out.code == 2 and "simulated" in out.message
    _assert_restored(path, src, before)                          # committed: the marker is gone


def test_confirmation_shows_the_backup(tmp_path):                                      # V4
    path = db_path_in(tmp_path)
    src = build(path)
    os.utime(src, (1_700_000_000, 1_700_000_000))
    import time
    asked = []
    assert restore_backup(path, src, max_bytes=2**30, confirm=lambda q: asked.append(q) or False).code == 1
    local = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1_700_000_000))
    for part in (src, local, "local time", f"{os.path.getsize(src)} bytes", "version:  1", "will be lost"):
        assert part in asked[0]


# ------------------------------------------------------------------ the marker itself
def test_marker_content_and_order(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-journal",))
    before = db_files(path)
    seen = {}

    def look(stage):
        if stage == "marker-written":                            # written before the folder exists
            p = os.path.join(data_dir(path), MARKER)
            seen.update(json.loads(read(p)), mode=mode(p), size=os.path.getsize(p), dirs=pre_dirs(path),
                        temp_id=ident(os.path.join(data_dir(path), temps(path)[0])))
    assert _restore(path, src, look).code == 0
    assert (seen["version"], seen["mode"], seen["dirs"]) == (1, 0o600, []) and seen["size"] <= 4096
    assert [os.path.join(backups_dir(path), seen["pre_restore"])] == pre_dirs(path)
    assert {f["name"]: (f["dev"], f["ino"]) for f in seen["files"]} == {n: v[0] for n, v in before.items()}
    assert (seen["temp"]["dev"], seen["temp"]["ino"]) == seen["temp_id"]


@pytest.mark.parametrize("where", ["create", "file-fsync", "dir-fsync"])
def test_marker_creation_failure_aborts_with_nothing_moved(tmp_path, monkeypatch, where):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-wal",))
    before = db_files(path)
    if where == "create":
        def fail_open(*a, **k):
            raise OSError("injected")
        monkeypatch.setattr(rm, "secure_file", fail_open)
    else:
        real, marker, n = os.fsync, os.path.join(data_dir(path), MARKER), {"calls": 0}

        def fail_fsync(fd):
            if os.path.exists(marker):
                n["calls"] += 1
                if n["calls"] == (1 if where == "file-fsync" else 2):
                    raise OSError("injected")
            return real(fd)
        monkeypatch.setattr(os, "fsync", fail_fsync)
    out = _restore(path, src)
    monkeypatch.undo()
    assert out.code == 1 and "nothing changed" in out.message
    assert pre_dirs(path) == []
    _assert_original(path, before)


def test_pre_restore_name_collision_retries(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    src = build(path)
    monkeypatch.setattr(bk, "_stamp", lambda: "20261124T000000.000000Z")
    taken = os.path.join(backups_dir(path), "pre-restore-20261124T000000.000000Z-aaaaaaaa")
    os.mkdir(taken, 0o700)
    real, names = bk.secrets.token_hex, iter(["aaaaaaaa", "bbbbbbbb"])
    monkeypatch.setattr(bk.secrets, "token_hex", lambda n: next(names) if n == 4 else real(n))
    out = _restore(path, src)
    assert out.code == 0 and out.pre_restore_dir.endswith("-bbbbbbbb") and os.listdir(taken) == []
    _assert_clean(path)


def _crashed(tmp_path, stage="before-publish"):
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-wal",))
    before = db_files(path)
    assert run_with_hook("restore", path, src, stage).returncode == 9
    return path, src, before, os.path.join(data_dir(path), MARKER)


def _assert_recovery_refuses(path, code=2):
    state = snapshot(data_dir(path))
    out = _recover(path)
    assert out.code == code and "nothing changed" in out.message, out.message
    assert snapshot(data_dir(path)) == state
    return out


@pytest.mark.parametrize("problem", ["symlink", "directory", "fifo", "hard link", "oversized", "corrupt",
                                     "empty", "nested"])
def test_unsafe_marker_files_are_refused(tmp_path, problem):
    path, src, _before, marker = _crashed(tmp_path)
    content = read(marker)
    if problem == "hard link":
        os.link(marker, os.path.join(tmp_path, "alias"))
    else:
        os.unlink(marker)
        if problem == "symlink":
            write(os.path.join(tmp_path, "real.json"), content)
            os.symlink(os.path.join(tmp_path, "real.json"), marker)
        elif problem == "directory":
            os.mkdir(marker, 0o700)
        elif problem == "fifo":
            os.mkfifo(marker, 0o600)
        else:
            write(marker, {"oversized": content + b" " * 4096, "corrupt": content[:-5], "empty": b"",
                           "nested": b"[" * 4000}[problem])
    _assert_recovery_refuses(path)
    with pytest.raises(StorageStartupError, match="--recover-restore"):
        start_and_count(path)                                    # any object with that name blocks startup


def test_marker_owned_by_someone_else_is_refused(tmp_path, monkeypatch):
    path, _src, _before, _marker = _crashed(tmp_path)
    data = bk.DataDir(path).open_readonly()
    try:
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 12345)
        with pytest.raises(rm.MarkerError, match="owned by you"):
            rm.read_marker(data.fd, data.db_file_names)
    finally:
        data.close()


def _set(key, value):
    return lambda m: m.__setitem__(key, value)


_HOSTILE = {
    "wrong version": _set("version", 2),
    "boolean version": _set("version", True),
    "missing key": lambda m: m.pop("temp"),
    "extra key": _set("stage", "moved"),
    "files not a list": _set("files", {}),
    "folder with parent": _set("pre_restore", "../pre-restore-20261124T000000.000000Z-aaaaaaaa"),
    "absolute folder": _set("pre_restore", "/tmp"),
    "folder with newline": lambda m: m.__setitem__("pre_restore", m["pre_restore"] + "\n"),
    "folder not a string": _set("pre_restore", 7),
    "temp is a path": lambda m: m["temp"].__setitem__("name", "../x"),
    "temp is the database": lambda m: m["temp"].__setitem__("name", "jarvis.db"),
    "file is a path": lambda m: m["files"][0].__setitem__("name", "/etc/passwd"),
    "file is not ours": lambda m: m["files"][0].__setitem__("name", "jarvis.db.lock"),
    "file listed twice": lambda m: m["files"].append(dict(m["files"][0])),
    "shared identity": lambda m: m["files"][0].__setitem__("ino", m["files"][1]["ino"]),
    "negative inode": lambda m: m["files"][0].__setitem__("ino", -1),
    "inode not a number": lambda m: m["files"][0].__setitem__("ino", "1"),
    "another device": lambda m: m["files"][0].__setitem__("dev", m["files"][0]["dev"] + 1),
}


@pytest.mark.parametrize("change", list(_HOSTILE))
def test_hostile_marker_content_is_refused(tmp_path, change):
    path, _src, _before, marker = _crashed(tmp_path)
    content = json.loads(read(marker))
    _HOSTILE[change](content)
    write(marker, json.dumps(content).encode())
    _assert_recovery_refuses(path)


def test_device_number_changed_by_a_reboot(tmp_path):
    """macOS may renumber a volume. The same data folder (same inode) is still recognised."""
    path, _src, before, marker = _crashed(tmp_path)
    content = json.loads(read(marker))
    for obj in [content["data_dir"], content["temp"], *content["files"]]:
        obj["dev"] += 7
    write(marker, json.dumps(content).encode())
    assert _recover(path).code == 0
    _assert_original(path, before)


def test_marker_from_another_folder_is_refused(tmp_path):
    path, _src, _before, marker = _crashed(tmp_path)
    content = json.loads(read(marker))
    for obj in [content["data_dir"], content["temp"], *content["files"]]:
        obj["dev"] += 7
    content["data_dir"]["ino"] += 1
    write(marker, json.dumps(content).encode())
    _assert_recovery_refuses(path)


# ------------------------------------------------------------------ ambiguous states: exit 2, untouched
def _swap(p):
    os.unlink(p)
    write(p, b"something else")


_AMBIGUOUS = {
    "new database": ("before-publish", lambda p, pre: write(p, b"new")),
    "new unrecorded sidecar": ("before-publish", lambda p, pre: write(p + "-journal", b"new")),
    "original lost": ("before-publish", lambda p, pre: os.unlink(os.path.join(pre, "jarvis.db"))),
    "original replaced": ("before-publish", lambda p, pre: _swap(os.path.join(pre, "jarvis.db"))),
    "extra file in the folder": ("before-publish",
                                 lambda p, pre: write(os.path.join(pre, "jarvis.db-shm"), b"x")),
    "temp replaced": ("before-publish",
                      lambda p, pre: _swap(os.path.join(os.path.dirname(p), temps(p)[0]))),
    "restored database replaced": ("temp-removed", lambda p, pre: _swap(p)),
    "sidecar next to the restored database": ("after-publish", lambda p, pre: write(p + "-wal", b"new")),
    "original lost after the commit": ("after-publish",
                                       lambda p, pre: os.unlink(os.path.join(pre, "jarvis.db-wal"))),
}


@pytest.mark.parametrize("case", list(_AMBIGUOUS))
def test_ambiguous_state_is_left_alone(tmp_path, case):
    stage, change = _AMBIGUOUS[case]
    path, _src, _before, _marker = _crashed(tmp_path, stage)
    change(path, pre_dirs(path)[0])
    out = _assert_recovery_refuses(path)
    assert "Where everything is:" in out.message
    assert "original jarvis.db:" in out.message and "original jarvis.db-wal:" in out.message
    assert ("NOT FOUND" in out.message) or "lost" not in case


def test_ambiguous_state_names_where_a_file_went(tmp_path):
    path, _src, _before, _marker = _crashed(tmp_path)
    moved = os.path.join(backups_dir(path), "my-copy.db")
    os.link(os.path.join(pre_dirs(path)[0], "jarvis.db"), moved)
    os.unlink(os.path.join(pre_dirs(path)[0], "jarvis.db"))
    assert moved in _assert_recovery_refuses(path).message


def test_missing_backups_folder_needs_attention(tmp_path):
    path, _src, _before, _marker = _crashed(tmp_path)
    os.rename(backups_dir(path), backups_dir(path) + "-elsewhere")
    _assert_recovery_refuses(path)


def test_recovery_never_renames(tmp_path, monkeypatch):
    path, _src, before, _marker = _crashed(tmp_path)

    def forbidden(*a, **k):
        raise AssertionError("rename/replace used")
    monkeypatch.setattr(os, "rename", forbidden)
    monkeypatch.setattr(os, "replace", forbidden)
    assert _recover(path).code == 0
    _assert_original(path, before)


def test_recovery_interrupted_by_an_exception(tmp_path):
    path, _src, before, _marker = _crashed(tmp_path)
    said = []
    with pytest.raises(KeyboardInterrupt):
        _recover(path, _raise_at("rolled-back:jarvis.db-wal", KeyboardInterrupt()), report=said.append)
    assert "Run python -m backend --recover-restore again" in said[0] and pre_dirs(path)[0] in said[0]
    out = _recover(path, _raise_at("temp-removed", OSError("injected")))
    assert out.code == 1 and "again" in out.message
    assert _recover(path, confirm=NO).code == 1
    assert _recover(path).code == 0
    _assert_original(path, before)


def test_no_name_is_removed_before_the_other_one_is_durable(tmp_path, monkeypatch):
    """Power-loss order for every move: the new name's folder is fsynced before the old name goes."""
    path = db_path_in(tmp_path)
    src = build(path, sidecars=("-wal",))
    events = []
    real_link, real_unlink, real_fsync = os.link, os.unlink, os.fsync

    def link(a, b, **k):
        real_link(a, b, **k)
        events.append(("link", b, os.fstat(k["dst_dir_fd"]).st_ino))

    def unlink(name, **k):
        if name in NAMES:
            new = [e for e in events if e[:2] == ("link", name)][-1]
            assert ("fsync", None, new[2]) in events[events.index(new):], name
            events.append(("unlink", name, None))
        real_unlink(name, **k)

    def fsync(fd):
        real_fsync(fd)
        events.append(("fsync", None, os.fstat(fd).st_ino))
    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", fsync)
    assert _restore(path, src, _raise_at("before-publish", OSError("injected"))).code == 1
    assert [e[1] for e in events if e[0] == "unlink"] == ["jarvis.db", "jarvis.db-wal", "jarvis.db-wal",
                                                         "jarvis.db"]      # aside, then back
