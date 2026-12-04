"""Filesystem safety (design §5): exact modes, tighten-only, no symlinks, no chown."""
import errno
import os
import socket
from pathlib import Path

import pytest

from backend.storage import files
from backend.storage.files import (DataDir, InstanceLock, MissingDirectoryError, StorageStartupError,
                                   UnsafePathError, enforce, secure_file)
from p1_support import mode, real_dir, umask


def _open_all(base: Path, *, create_db: bool = True) -> DataDir:
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    d.check_db_files(create_db=create_db)
    return d


@pytest.mark.parametrize("mask", [0o000, 0o077, 0o022])
def test_created_with_exact_modes(tmp_path, mask):
    base = real_dir(tmp_path)
    with umask(mask):
        d = _open_all(base)
        lock = InstanceLock()
        lock.acquire(d.fd, "jarvis.db.lock")
    try:
        assert mode(base / "data") == 0o700
        assert mode(base / "data" / "backups") == 0o700
        assert mode(base / "data" / "jarvis.db") == 0o600
        assert mode(base / "data" / "jarvis.db.lock") == 0o600
    finally:
        lock.release()
        d.close()


@pytest.mark.parametrize("dir_mode,file_mode", [(0o755, 0o644), (0o777, 0o666), (0o2755, 0o4644),
                                                 (0o1700, 0o600)])
def test_owned_loose_modes_are_tightened(tmp_path, jarvis_logs, dir_mode, file_mode):
    base = real_dir(tmp_path)
    (base / "data").mkdir()
    (base / "data" / "jarvis.db").write_bytes(b"")
    (base / "data" / "jarvis.db-wal").write_bytes(b"")
    os.chmod(base / "data", dir_mode)
    os.chmod(base / "data" / "jarvis.db", file_mode)
    os.chmod(base / "data" / "jarvis.db-wal", file_mode)
    d = _open_all(base)
    d.close()
    assert mode(base / "data") == 0o700
    assert mode(base / "data" / "jarvis.db") == 0o600
    assert mode(base / "data" / "jarvis.db-wal") == 0o600
    assert "restricted permissions on data directory" in jarvis_logs.text


@pytest.mark.parametrize("kind,bad", [("file", 0o400), ("file", 0o200), ("dir", 0o500)])
def test_missing_owner_bits_refused_never_added(tmp_path, kind, bad):
    base = real_dir(tmp_path)
    (base / "data").mkdir(mode=0o700)
    target = base / "data" / ("jarvis.db" if kind == "file" else "backups")
    if kind == "file":
        target.write_bytes(b"")
    else:
        target.mkdir()
    os.chmod(target, bad)
    try:
        with pytest.raises(UnsafePathError, match="owner permissions"):
            _open_all(base)
    finally:
        assert mode(target) == bad          # never loosened
        os.chmod(target, 0o700)


def test_data_dir_symlink_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "elsewhere").mkdir(mode=0o700)
    (base / "data").symlink_to(base / "elsewhere")
    with pytest.raises(UnsafePathError, match="symbolic link"):
        DataDir(str(base / "data" / "jarvis.db")).open()


def test_symlink_in_ancestor_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "real").mkdir(mode=0o700)
    (base / "link").symlink_to(base / "real")
    with pytest.raises(UnsafePathError, match="symbolic link"):
        DataDir(str(base / "link" / "data" / "jarvis.db")).open()


@pytest.mark.parametrize("name", ["jarvis.db", "jarvis.db-wal", "jarvis.db-shm", "jarvis.db-journal"])
def test_symlinked_db_files_refused(tmp_path, name):
    base = real_dir(tmp_path)
    (base / "data").mkdir(mode=0o700)
    (base / "victim").write_bytes(b"")
    (base / "data" / name).symlink_to(base / "victim")
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    try:
        with pytest.raises(UnsafePathError, match="symbolic link"):
            d.check_db_files(create_db=True)
    finally:
        d.close()


def test_symlinked_backups_dir_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "data").mkdir(mode=0o700)
    (base / "other").mkdir(mode=0o700)
    (base / "data" / "backups").symlink_to(base / "other")
    with pytest.raises(UnsafePathError, match="symbolic link"):
        DataDir(str(base / "data" / "jarvis.db")).open()


def test_symlinked_lock_refused(tmp_path):
    base = real_dir(tmp_path)
    d = _open_all(base)
    try:
        (base / "victim").write_bytes(b"")
        (base / "data" / "jarvis.db.lock").symlink_to(base / "victim")
        with pytest.raises(UnsafePathError, match="symbolic link"):
            InstanceLock().acquire(d.fd, "jarvis.db.lock")
    finally:
        d.close()


def test_parent_writable_by_others_refused_unless_sticky(tmp_path):
    base = real_dir(tmp_path)
    shared = base / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    with pytest.raises(UnsafePathError, match="writable by other users"):
        DataDir(str(shared / "data" / "jarvis.db")).open()
    os.chmod(shared, 0o1777)                     # sticky: allowed (like /tmp)
    DataDir(str(shared / "data" / "jarvis.db")).open().close()


def test_fifo_where_file_expected_refused_without_hanging(tmp_path):
    base = real_dir(tmp_path)
    (base / "data").mkdir(mode=0o700)
    os.mkfifo(base / "data" / "jarvis.db", 0o600)
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    try:
        with pytest.raises(UnsafePathError, match="not a regular file"):
            d.check_db_files(create_db=True)
    finally:
        d.close()


def test_directory_where_file_expected_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "data" / "jarvis.db").mkdir(parents=True, mode=0o700)
    os.chmod(base / "data", 0o700)
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    try:
        with pytest.raises(UnsafePathError, match="not a regular file"):
            d.check_db_files(create_db=True)
    finally:
        d.close()


def test_socket_where_file_expected_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "data").mkdir(mode=0o700)
    old = os.getcwd()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        os.chdir(base / "data")
        s.bind("jarvis.db")                       # relative: avoids the AF_UNIX path-length limit
    finally:
        os.chdir(old)
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    try:
        with pytest.raises(UnsafePathError, match="not a regular file"):
            d.check_db_files(create_db=True)
    finally:
        d.close()
        s.close()


def test_file_where_directory_expected_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "data").write_bytes(b"")
    with pytest.raises(UnsafePathError, match="not a directory"):
        DataDir(str(base / "data" / "jarvis.db")).open()


def test_hard_linked_db_refused(tmp_path):
    base = real_dir(tmp_path)
    (base / "data").mkdir(mode=0o700)
    (base / "data" / "jarvis.db").write_bytes(b"")
    os.chmod(base / "data" / "jarvis.db", 0o600)
    os.link(base / "data" / "jarvis.db", base / "alias.db")
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    try:
        with pytest.raises(UnsafePathError, match="hard link"):
            d.check_db_files(create_db=True)
    finally:
        d.close()


def test_foreign_owner_refused(tmp_path, monkeypatch):
    base = real_dir(tmp_path)
    p = base / "f"
    p.write_bytes(b"")
    fd = os.open(p, os.O_RDONLY)
    try:
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 12345)
        with pytest.raises(UnsafePathError, match="owned by another user"):
            enforce(fd, "file", "f")
    finally:
        os.close(fd)


def test_fchmod_failure_refused(tmp_path, monkeypatch):
    base = real_dir(tmp_path)
    (base / "data").mkdir()
    os.chmod(base / "data", 0o755)

    def fail(*a):
        raise PermissionError("nope")
    monkeypatch.setattr(os, "fchmod", fail)
    with pytest.raises(UnsafePathError, match="could not restrict"):
        DataDir(str(base / "data" / "jarvis.db")).open()


def test_fchmod_without_effect_refused(tmp_path, monkeypatch):
    base = real_dir(tmp_path)
    (base / "data").mkdir()
    os.chmod(base / "data", 0o755)
    monkeypatch.setattr(os, "fchmod", lambda fd, m: None)
    with pytest.raises(UnsafePathError, match="could not restrict"):
        DataDir(str(base / "data" / "jarvis.db")).open()


def test_ownership_never_changed(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("ownership change attempted")
    for name in ("chown", "fchown", "lchown"):
        monkeypatch.setattr(os, name, boom, raising=False)
    base = real_dir(tmp_path)
    (base / "data").mkdir()
    os.chmod(base / "data", 0o755)
    d = _open_all(base)
    lock = InstanceLock()
    lock.acquire(d.fd, "jarvis.db.lock")
    lock.release()
    d.close()
    src = Path(files.__file__).read_text()
    assert "chown" not in src.replace("no chown/fchown/lchown", "")


def test_instance_lock_is_exclusive_and_lock_file_kept(tmp_path):
    base = real_dir(tmp_path)
    d = _open_all(base)
    first, second = InstanceLock(), InstanceLock()
    try:
        first.acquire(d.fd, "jarvis.db.lock")
        with pytest.raises(StorageStartupError, match="another JARVIS instance"):
            second.acquire(d.fd, "jarvis.db.lock")          # same process, separate open(): A9
        first.release()
        assert (base / "data" / "jarvis.db.lock").exists()
        second.acquire(d.fd, "jarvis.db.lock")
    finally:
        second.release()
        first.release()
        d.close()


def test_exclusive_create_refuses_existing(tmp_path):
    base = real_dir(tmp_path)
    d = _open_all(base)
    try:
        with pytest.raises(FileExistsError):
            secure_file(d.fd, "jarvis.db", "data/jarvis.db", create=True, exclusive=True)
    finally:
        d.close()


# --------------------------------------------------- missing parent folders (S2 finding 5)
def test_missing_parent_is_a_clear_storage_error(tmp_path):
    base = real_dir(tmp_path)
    with pytest.raises(MissingDirectoryError) as e:
        DataDir(str(base / "missing" / "data" / "jarvis.db")).open()
    assert isinstance(e.value, StorageStartupError)
    assert e.value.path == str(base / "missing")
    msg = str(e.value)
    assert "does not exist" in msg and "JARVIS_DB_PATH" in msg and str(base / "missing") in msg
    assert not (base / "missing").exists()                     # nothing is created above data/


def test_missing_grandparent_reports_nearest_missing_folder(tmp_path):
    base = real_dir(tmp_path)
    with pytest.raises(MissingDirectoryError) as e:
        DataDir(str(base / "a" / "b" / "data" / "jarvis.db")).open()
    assert e.value.path == str(base / "a" / "b")
    assert not (base / "a").exists()


def test_parent_removed_after_check_is_still_clear(tmp_path, monkeypatch):
    base = real_dir(tmp_path)
    monkeypatch.setattr(files, "check_ancestors", lambda path: None)   # simulate the race
    with pytest.raises(MissingDirectoryError) as e:
        DataDir(str(base / "gone" / "data" / "jarvis.db")).open()
    assert e.value.path == str(base / "gone")


def test_parent_really_removed_between_check_and_open(tmp_path, monkeypatch):
    base = real_dir(tmp_path)
    (base / "parent").mkdir()
    real_check = files.check_ancestors

    def check_then_remove(path):
        real_check(path)                                           # passes: parent exists
        (base / "parent").rmdir()                                  # then it disappears
    monkeypatch.setattr(files, "check_ancestors", check_then_remove)
    with pytest.raises(MissingDirectoryError) as e:
        DataDir(str(base / "parent" / "data" / "jarvis.db")).open()
    assert e.value.path == str(base / "parent") and not (base / "parent").exists()


# errno raised by lstat in check_ancestors -> exception type expected
_LSTAT_CASES = [
    (errno.ENOENT, MissingDirectoryError),
    (errno.EACCES, PermissionError),
    (errno.ENOTDIR, NotADirectoryError),
    (errno.ELOOP, OSError),
    (errno.EIO, OSError),
]


@pytest.mark.parametrize("err,expected", _LSTAT_CASES)
def test_check_ancestors_error_mapping(tmp_path, monkeypatch, err, expected):
    base = real_dir(tmp_path)
    real_lstat = os.lstat

    def failing(path, *a, **k):
        if str(path) == str(base):
            raise OSError(err, os.strerror(err), str(path))
        return real_lstat(path, *a, **k)
    monkeypatch.setattr(os, "lstat", failing)
    with pytest.raises(expected) as e:
        files.check_ancestors(str(base / "data"))
    assert e.value.errno == err if not isinstance(e.value, StorageStartupError) else True
    if expected is not MissingDirectoryError:
        assert not isinstance(e.value, StorageStartupError)        # not converted or masked


# errno raised by os.open in open_dir_abs -> exception type expected
_OPEN_CASES = [
    (errno.ENOENT, MissingDirectoryError),
    (errno.ELOOP, UnsafePathError),                                # existing S2 behaviour
    (errno.ENOTDIR, UnsafePathError),                              # existing S2 behaviour
    (errno.EACCES, PermissionError),
    (errno.EIO, OSError),
    (errno.EMFILE, OSError),
]


@pytest.mark.parametrize("err,expected", _OPEN_CASES)
def test_open_dir_abs_error_mapping(tmp_path, monkeypatch, err, expected):
    base = real_dir(tmp_path)
    target = str(base / "parent")
    real_open = os.open

    def failing(path, *a, **k):
        if str(path) == target:
            raise OSError(err, os.strerror(err), str(path))
        return real_open(path, *a, **k)
    monkeypatch.setattr(os, "open", failing)
    with pytest.raises(expected) as e:
        files.open_dir_abs(target, "parent")
    if expected in (PermissionError, OSError):
        assert e.value.errno == err and not isinstance(e.value, StorageStartupError)
    if expected is MissingDirectoryError:
        assert e.value.path == target


def test_permission_errors_stay_distinct_from_missing(tmp_path):
    base = real_dir(tmp_path)
    locked = base / "locked"
    (locked / "inner").mkdir(parents=True)
    os.chmod(locked, 0o000)                                        # can't look inside: EACCES
    try:
        with pytest.raises(PermissionError) as e:
            DataDir(str(locked / "inner" / "data" / "jarvis.db")).open()
        assert not isinstance(e.value, StorageStartupError)
    finally:
        os.chmod(locked, 0o700)


def test_missing_sidecar_is_still_not_an_error(tmp_path):
    base = real_dir(tmp_path)
    d = DataDir(str(base / "data" / "jarvis.db")).open()
    try:
        assert files.check_existing_file(d.fd, "jarvis.db-wal", "data/jarvis.db-wal") is None
        with pytest.raises(FileNotFoundError):                     # ENOENT unchanged for files
            secure_file(d.fd, "absent", "data/absent", create=False)
    finally:
        d.close()


def test_file_in_path_is_not_reported_as_missing(tmp_path):
    base = real_dir(tmp_path)
    (base / "afile").write_bytes(b"")
    with pytest.raises(NotADirectoryError):                     # unchanged: not converted
        DataDir(str(base / "afile" / "x" / "data" / "jarvis.db")).open()
    with pytest.raises(UnsafePathError, match="not a plain directory"):
        DataDir(str(base / "afile" / "data" / "jarvis.db")).open()


def test_existing_parent_still_creates_only_the_data_folder(tmp_path):
    base = real_dir(tmp_path)
    (base / "parent").mkdir()
    DataDir(str(base / "parent" / "data" / "jarvis.db")).open().close()
    assert mode(base / "parent" / "data") == 0o700
