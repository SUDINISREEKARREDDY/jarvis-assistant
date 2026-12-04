"""Filesystem safety for JARVIS data (design §5).

Rules:
* Symlinks are never followed: ancestors are checked with realpath/lstat, the
  final objects are opened with O_NOFOLLOW, and every check is made with
  fstat() on the opened descriptor (no time-of-check/time-of-use gap).
* Permissions are only ever *tightened*, and only on objects owned by the
  current user that have the expected type. Anything else refuses startup.
* Ownership is never changed: there is no chown/fchown/lchown in this module.
* Directories are 0700; database, WAL, SHM, journal, lock and backup files are 0600.

Threat model: other local users and misconfiguration (symlinked or shared data
directories, files that are too open). Malware running as the same user can
read the database anyway and is out of scope.
"""
from __future__ import annotations

import errno
import fcntl
import logging
import os
import stat
from typing import List, NamedTuple, Optional, Tuple

log = logging.getLogger("jarvis.storage")

DIR_MODE = 0o700
FILE_MODE = 0o600
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")       # every file SQLite may keep next to a database
_OWNER_BITS = {"dir": 0o700, "file": 0o600}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK   # NONBLOCK: FIFOs can't hang us


class StorageStartupError(RuntimeError):
    """Startup must stop. The message names the object, never file contents."""


class UnsafePathError(StorageStartupError):
    pass


class MissingDirectoryError(StorageStartupError):
    """A folder above the data folder does not exist. JARVIS creates only the data
    folder itself, never the folders above it."""

    def __init__(self, path: str) -> None:
        super().__init__(
            f"the folder {path} does not exist. JARVIS creates only the final data folder, not "
            f"the folders above it: create {path}, or set JARVIS_DB_PATH to a location inside "
            f"an existing folder")
        self.path = path


class MissingDataError(StorageStartupError):
    """The data folder or data/backups does not exist and must not be created."""


class Identity(NamedTuple):
    dev: int
    ino: int


def identity(st: os.stat_result) -> Identity:
    return Identity(st.st_dev, st.st_ino)


def check_ancestors(dir_abs: str) -> None:
    """Every ancestor of the data directory must be a plain directory (no symlink
    anywhere in the path), owned by root or the current user, and not writable by
    group/others unless the sticky bit is set."""
    if not os.path.isabs(dir_abs) or os.path.realpath(dir_abs) != dir_abs:
        raise UnsafePathError(f"the data path {dir_abs} contains a symbolic link or is not absolute")
    euid = os.geteuid()
    cur = os.path.dirname(dir_abs)
    while True:
        try:
            st = os.lstat(cur)
        except FileNotFoundError:                 # ENOENT only; other errors propagate unchanged
            raise MissingDirectoryError(cur) from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(f"{cur} is not a plain directory")
        if st.st_uid not in (0, euid):
            raise UnsafePathError(f"{cur} is owned by another user")
        if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
            raise UnsafePathError(f"{cur} is writable by other users")
        if cur == "/":
            return
        cur = os.path.dirname(cur)


def enforce(fd: int, kind: str, label: str) -> os.stat_result:
    """Check an open descriptor; tighten its mode if needed. Returns the final stat."""
    st = os.fstat(fd)
    if kind == "dir" and not stat.S_ISDIR(st.st_mode):
        raise UnsafePathError(f"{label} is not a directory")
    if kind == "file" and not stat.S_ISREG(st.st_mode):
        raise UnsafePathError(f"{label} is not a regular file")
    if st.st_uid != os.geteuid():
        raise UnsafePathError(f"{label} is owned by another user")
    if kind == "file" and st.st_nlink != 1:
        raise UnsafePathError(f"{label} has more than one hard link")
    current = stat.S_IMODE(st.st_mode)
    target = DIR_MODE if kind == "dir" else FILE_MODE
    if current & _OWNER_BITS[kind] != _OWNER_BITS[kind]:
        raise UnsafePathError(f"{label} is missing owner permissions")    # never add bits
    if current != target:
        try:
            os.fchmod(fd, target)          # only removes group/other/setuid/setgid/sticky bits
        except OSError:
            raise UnsafePathError(f"could not restrict permissions on {label}") from None
        st = os.fstat(fd)
        if stat.S_IMODE(st.st_mode) != target:
            raise UnsafePathError(f"could not restrict permissions on {label}")
        log.warning("restricted permissions on %s from %03o to %03o", label, current, target)
    return st


def open_dir_abs(path: str, label: str) -> int:
    """Open an absolute directory path without following a final symlink."""
    try:
        return os.open(path, _DIR_FLAGS)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise UnsafePathError(f"{label} is a symbolic link or not a directory") from None
        if e.errno == errno.ENOENT:               # e.g. removed after check_ancestors ran
            raise MissingDirectoryError(path) from None
        raise


def secure_dir(parent_fd: int, name: str, label: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, DIR_MODE, dir_fd=parent_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise UnsafePathError(f"{label} is a symbolic link or not a directory") from None
        if e.errno == errno.EACCES:
            raise UnsafePathError(f"{label} is missing owner permissions") from None
        raise
    try:
        enforce(fd, "dir", label)
    except BaseException:
        os.close(fd)
        raise
    return fd


def secure_file(dir_fd: int, name: str, label: str, *, create: bool,
                exclusive: bool = False) -> int:
    try:
        if exclusive:
            fd = os.open(name, _FILE_FLAGS | os.O_CREAT | os.O_EXCL, FILE_MODE, dir_fd=dir_fd)
        else:
            try:
                fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
            except FileNotFoundError:
                if not create:
                    raise
                fd = os.open(name, _FILE_FLAGS | os.O_CREAT | os.O_EXCL, FILE_MODE, dir_fd=dir_fd)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise UnsafePathError(f"{label} is a symbolic link") from None
        if e.errno in (errno.EISDIR, errno.ENXIO, errno.EOPNOTSUPP, errno.ENOTSUP):
            raise UnsafePathError(f"{label} is not a regular file") from None
        if e.errno == errno.EACCES:
            raise UnsafePathError(f"{label} is missing owner permissions") from None
        raise
    try:
        enforce(fd, "file", label)
    except BaseException:
        os.close(fd)
        raise
    return fd


def check_existing_file(dir_fd: int, name: str, label: str) -> Optional[os.stat_result]:
    """Check (and tighten) a file only if it exists. Returns its stat, or None."""
    try:
        fd = secure_file(dir_fd, name, label, create=False)
    except FileNotFoundError:
        return None
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def name_stat(dir_fd: int, name: str) -> Optional[os.stat_result]:
    """lstat a name relative to a directory descriptor; None if it doesn't exist."""
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def name_has_identity(dir_fd: int, name: str, ident: Identity) -> bool:
    st = name_stat(dir_fd, name)
    return st is not None and stat.S_ISREG(st.st_mode) and identity(st) == ident


def inspect_name(dir_fd: int, name: str, kind: str, label: str) -> List[str]:
    """Report (never fix) what ``enforce`` would reject or tighten. lstat only: opens nothing."""
    st = name_stat(dir_fd, name)
    return [] if st is None else inspect_stat(st, kind, label)


def inspect_stat(st: os.stat_result, kind: str, label: str) -> List[str]:
    if stat.S_ISLNK(st.st_mode):
        return [f"{label} is a symbolic link"]
    if kind == "dir" and not stat.S_ISDIR(st.st_mode):
        return [f"{label} is not a directory"]
    if kind == "file" and not stat.S_ISREG(st.st_mode):
        return [f"{label} is not a regular file"]
    problems = []
    if st.st_uid != os.geteuid():
        problems.append(f"{label} is owned by another user")
    if kind == "file" and st.st_nlink != 1:
        problems.append(f"{label} has more than one hard link")
    current, target = stat.S_IMODE(st.st_mode), DIR_MODE if kind == "dir" else FILE_MODE
    if current != target:
        problems.append(f"{label} has permissions {current:03o}, expected {target:03o}")
    return problems


def lock_is_held(data_fd: int, name: str) -> Optional[bool]:
    """Probe an existing lock file without writing: True if another process holds it, None if
    there is no usable lock file. Never creates it; a shared lock is taken and released at once."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=data_fd)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)


class InstanceLock:
    """Exclusive flock on <data>/jarvis.db.lock, held for the process lifetime.

    The lock file is never deleted (deleting lock files creates races)."""

    def __init__(self) -> None:
        self._fd: Optional[int] = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, data_fd: int, name: str) -> None:
        fd = secure_file(data_fd, name, f"data/{name}", create=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise StorageStartupError(
                "another JARVIS instance is using this database (stop it first)") from None
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


class DataDir:
    """The opened, checked data directory: <dir of db_path> with backups/ inside."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.path = os.path.dirname(db_path)
        self.db_name = os.path.basename(db_path)
        self.fd: Optional[int] = None
        self.backups_fd: Optional[int] = None

    @property
    def backups_path(self) -> str:
        return os.path.join(self.path, "backups")

    @property
    def sidecar_names(self) -> Tuple[str, ...]:
        return tuple(self.db_name + suffix for suffix in SIDECAR_SUFFIXES)

    @property
    def db_file_names(self) -> Tuple[str, ...]:
        """The database and every sidecar: always handled as one set."""
        return (self.db_name,) + self.sidecar_names

    def open(self, *, create: bool = True) -> "DataDir":
        """Open and tighten data/ and data/backups. With ``create=False`` (maintenance) both
        must already exist."""
        check_ancestors(self.path)
        parent_fd = open_dir_abs(os.path.dirname(self.path), "the data directory's parent")
        try:
            self.fd = secure_dir(parent_fd, os.path.basename(self.path), "data directory",
                                 create=create)
        except FileNotFoundError:
            raise MissingDataError(f"there is no data folder at {self.path}") from None
        finally:
            os.close(parent_fd)
        try:
            self.backups_fd = secure_dir(self.fd, "backups", "data/backups", create=create)
        except FileNotFoundError:
            self.close()
            raise MissingDataError(f"the folder {self.backups_path} is missing") from None
        except BaseException:
            self.close()
            raise
        return self

    def open_readonly(self) -> "DataDir":
        """Open for inspection only: nothing is created, locked, written or chmod-ed.

        ``fd`` stays None if there is no data folder, ``backups_fd`` if there is no usable
        backups folder. Objects that can't be opened safely raise StorageStartupError for data/
        and are left to ``inspect_name`` for data/backups."""
        check_ancestors(self.path)
        parent_fd = open_dir_abs(os.path.dirname(self.path), "the data directory's parent")
        try:
            self.fd = os.open(os.path.basename(self.path), _DIR_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            return self
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise UnsafePathError("data directory is a symbolic link or not a directory") from None
            raise UnsafePathError(f"data directory can't be opened ({type(e).__name__})") from None
        finally:
            os.close(parent_fd)
        try:
            self.backups_fd = os.open("backups", _DIR_FLAGS, dir_fd=self.fd)
        except OSError:
            self.backups_fd = None
        return self

    def close(self) -> None:
        for attr in ("backups_fd", "fd"):
            fd = getattr(self, attr)
            if fd is not None:
                setattr(self, attr, None)
                os.close(fd)

    def check_db_files(self, *, create_db: bool) -> Tuple[Optional[os.stat_result], ...]:
        """Check the database's sidecars (before SQLite opens them) and the database file."""
        wal = check_existing_file(self.fd, self.db_name + "-wal", f"data/{self.db_name}-wal")
        shm = check_existing_file(self.fd, self.db_name + "-shm", f"data/{self.db_name}-shm")
        journal = check_existing_file(self.fd, self.db_name + "-journal",
                                      f"data/{self.db_name}-journal")
        if create_db:
            fd = secure_file(self.fd, self.db_name, f"data/{self.db_name}", create=True)
            try:
                db = os.fstat(fd)
            finally:
                os.close(fd)
        else:
            db = check_existing_file(self.fd, self.db_name, f"data/{self.db_name}")
        return db, wal, shm, journal
