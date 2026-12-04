"""Backups, restore and file verification (design §4.5, §4.6; revisions 6–8).

SQLite never opens a backup or temporary file by path:
* backup:  live connection → in-memory copy → serialize() → bytes written through
           our own descriptor → read back → deserialize() → checks → link() publish
* restore: backup bytes copied through descriptors → read back → deserialize() checks
           → restore marker written → current files moved aside with link/unlink (never
           rename, which would overwrite) → link() the restored file into place → marker
           removed. An interrupted restore is settled by --recover-restore
           (docs/S5_RESTORE_AND_RECOVERY.md).

Peak memory is about 3× the database size for a backup and 2× for a restore or
check, so the database size is checked against ``max_bytes`` *before* any large
allocation.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import signal
import sqlite3
import stat
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from backend.storage.files import (DataDir, Identity, InstanceLock, MissingDataError,
                                   StorageStartupError, enforce, identity, name_has_identity,
                                   name_stat, secure_file)
from backend.storage.migrations import APPLICATION_ID, MIGRATIONS, MigrationError, verify_ledger
from backend.storage.restore_marker import (MARKER_NAME, PRE_RESTORE_RE, RECOVER_COMMAND, RECOVER_HINT,
                                            MarkerError, RecordedFile, RestoreMarker, marker_present,
                                            read_marker, remove_marker, write_marker)

log = logging.getLogger("jarvis.storage")

BACKUP_NAME_RE = re.compile(r"^jarvis-\d{8}T\d{6}\.\d{6}Z-v\d+-[0-9a-f]{8}\.db$")
TEMP_RE = re.compile(r"^\.jarvis-[0-9a-f]{32}\.tmp$")
MAGIC = b"SQLite format 3\x00"
CHUNK = 2**20

Hook = Optional[Callable[[str], None]]
Report = Callable[[str], None]


class BackupError(RuntimeError):
    pass


class BackupTooLarge(BackupError):
    pass


class PublishedBackup(str):
    """The published backup's name, plus the identity (device, inode) of the verified file."""
    identity: Identity

    def __new__(cls, name: str, ident: Identity) -> "PublishedBackup":
        self = super().__new__(cls, name)
        self.identity = ident
        return self


def _stamp() -> str:
    t = time.time()
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(t)) + f".{int((t % 1) * 1e6):06d}Z"


def _hook(hook: Hook, stage: str) -> None:
    if hook is not None:
        hook(stage)


def header_fields(header: bytes) -> Tuple[int, int]:
    """(user_version, application_id) from a 100-byte SQLite header."""
    if len(header) < 100 or header[:16] != MAGIC:
        raise BackupError("not an SQLite database file")
    return int.from_bytes(header[60:64], "big"), int.from_bytes(header[68:72], "big")


def normalize_header(buf: bytearray) -> None:
    """Mark an image as rollback-journal mode (header bytes 18/19 = 1) instead of WAL (2).

    A backup is a standalone single file, and deserialize() cannot open a WAL-marked
    image in memory. Only copies are changed, never the live database; startup puts a
    restored database back into WAL mode."""
    for i in (18, 19):
        if buf[i] == 2:
            buf[i] = 1


def _write_all(fd: int, buf: memoryview) -> None:
    off = 0
    while off < len(buf):
        off += os.write(fd, buf[off:off + CHUNK])


def _read_back(fd: int, size: int) -> bytearray:
    back = bytearray(size)
    with os.fdopen(os.dup(fd), "rb", buffering=0) as f:
        f.seek(0)
        view = memoryview(back)
        got = 0
        while got < size:
            n = f.readinto(view[got:])
            if not n:
                break
            got += n
        view.release()
    if got != size:
        raise BackupError("short read while verifying")
    return back


def _sha256(buf) -> str:
    h = hashlib.sha256()
    with memoryview(buf) as mv:
        for off in range(0, len(mv), CHUNK):
            h.update(mv[off:off + CHUNK])
    return h.hexdigest()


@dataclass
class Verified:
    user_version: int
    digest: Optional[str] = None          # messages digest, when requested


def verify_bytes(buf, *, max_version: int, want_messages_digest: bool = False,
                 hook: Hook = None) -> Verified:
    """deserialize() a copy into memory and check it.

    A ``bytearray`` is modified in place: its header is marked as rollback-journal mode
    (see normalize_header). Other buffers are copied first. The caller's buffer stays
    alive during the checks, so this needs about 2× the database size."""
    from backend.storage.repositories import messages_digest
    version, app_id = header_fields(bytes(buf[:100]))
    if app_id != APPLICATION_ID:
        raise BackupError("not a JARVIS database")
    if version > max_version:
        raise BackupError("created by a newer JARVIS")
    if isinstance(buf, bytearray):
        normalize_header(buf)                     # in place: no extra copy
    elif buf[18] == 2 or buf[19] == 2:
        buf = bytearray(buf)
        normalize_header(buf)
    mem = sqlite3.connect(":memory:", isolation_level=None)
    try:
        mem.deserialize(buf)                      # SQLite takes its own copy
        _hook(hook, "E")
        if mem.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("integrity check failed")
        if mem.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("foreign key check failed")
        if (mem.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                or mem.execute("PRAGMA user_version").fetchone()[0] != version):
            raise BackupError("header mismatch")
        try:
            verify_ledger(mem, MIGRATIONS, version)
        except MigrationError as e:
            raise BackupError(str(e)) from None
        digest = messages_digest(mem) if (want_messages_digest and version >= 1) else None
        return Verified(version, digest)
    except sqlite3.DatabaseError as e:
        raise BackupError(f"the file is unreadable or corrupt ({type(e).__name__})") from None
    finally:
        mem.close()


# ------------------------------------------------------------------ backup
def remove_stale_temps(bfd: int) -> None:
    for name in os.listdir(bfd):
        if TEMP_RE.match(name):
            st = name_stat(bfd, name)
            if st is not None and stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid():
                try:
                    os.unlink(name, dir_fd=bfd)
                except OSError as e:
                    log.warning("could not remove stale backup temp: %s", type(e).__name__)


def prune(bfd: int, keep: int, just_made: str) -> None:
    """Keep ``just_made`` (always) plus the newest other backups, up to ``keep`` in total.
    "Newest" is by name, which starts with a UTC timestamp, so a clock that moved backwards
    must never make the new backup look like the oldest one."""
    names: List[str] = []
    newer = 0
    for name in os.listdir(bfd):
        if not BACKUP_NAME_RE.match(name) or name == just_made:
            continue
        if name.split("-")[1] > just_made.split("-")[1]:
            newer += 1
        st = name_stat(bfd, name)
        if st is None or not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            continue
        if st.st_nlink != 1:
            log.warning("backup %s has extra hard links; not pruned", name)
            continue
        names.append(name)
    if newer:
        log.warning("the new backup %s has an older timestamp than %d existing backup(s): the clock "
                    "moved backwards. The new backup is kept", just_made, newer)
    names.sort(reverse=True)                                  # newest first
    for name in names[max(keep - 1, 0):]:
        os.unlink(name, dir_fd=bfd)


def make_backup(conn: sqlite3.Connection, data: DataDir, *, max_bytes: int, keep: int,
                hook: Hook = None) -> PublishedBackup:
    """Runs on the database worker thread. Returns the published name and file identity."""
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    size = page_size * page_count
    if size > max_bytes:                                  # before any large allocation
        raise BackupTooLarge(f"database is {size / 2**20:.1f} MiB; backup limit is "
                             f"{max_bytes / 2**20:.0f} MiB (JARVIS_MAX_BACKUP_BYTES)")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    bfd = data.backups_fd
    remove_stale_temps(bfd)
    tmp = f".jarvis-{secrets.token_hex(16)}.tmp"
    fd: Optional[int] = None
    ident: Optional[Identity] = None
    published: Optional[str] = None
    try:
        mem = sqlite3.connect(":memory:", isolation_level=None)
        try:
            conn.backup(mem)
            _hook(hook, "A")
            blob = mem.serialize()
            _hook(hook, "B")
        finally:
            mem.close()
        _hook(hook, "B'")
        if len(blob) != size:
            raise BackupError("serialized size mismatch")
        v, app = header_fields(blob[:100])
        if app != APPLICATION_ID or v != version:
            raise BackupError("serialized header mismatch")
        header = bytearray(blob[:100])
        normalize_header(header)
        h = hashlib.sha256(header)
        with memoryview(blob) as mv:
            for off in range(100, len(mv), CHUNK):
                h.update(mv[off:off + CHUNK])
        digest = h.hexdigest()
        fd = secure_file(bfd, tmp, "backup temp", create=True, exclusive=True)
        ident = identity(os.fstat(fd))
        _write_all(fd, memoryview(header))
        with memoryview(blob) as mv:
            _write_all(fd, mv[100:])
        os.fsync(fd)
        _hook(hook, "C")
        del blob
        _hook(hook, "C'")
        back = _read_back(fd, size)
        _hook(hook, "D")
        if _sha256(back) != digest:
            raise BackupError("read-back mismatch")
        verify_bytes(back, max_version=len(MIGRATIONS), hook=hook)
        del back
        _hook(hook, "E'")
        if not name_has_identity(bfd, tmp, ident) or os.fstat(fd).st_nlink != 1:
            raise BackupError("the backup temp file was replaced")
        for _ in range(5):
            name = f"jarvis-{_stamp()}-v{version}-{secrets.token_hex(4)}.db"
            try:
                os.link(tmp, name, src_dir_fd=bfd, dst_dir_fd=bfd)        # never overwrites
            except FileExistsError:
                continue
            published = name
            break
        else:
            raise BackupError("could not choose a unique backup name")
        if not name_has_identity(bfd, published, ident):
            raise BackupError("the published backup is not the verified file")
        os.fsync(bfd)                                     # ── COMMIT POINT
        _hook(hook, "F")
    except BaseException:
        if published is not None and name_has_identity(bfd, published, ident):
            try:
                os.unlink(published, dir_fd=bfd)
            except OSError:
                pass
        if ident is not None and name_has_identity(bfd, tmp, ident):
            try:
                os.unlink(tmp, dir_fd=bfd)
            except OSError:
                pass
        if fd is not None:
            os.close(fd)
        raise
    # cleanup after the commit point: warnings only
    try:
        if name_has_identity(bfd, tmp, ident):
            os.unlink(tmp, dir_fd=bfd)
    except OSError as e:
        log.warning("could not remove backup temp: %s", type(e).__name__)
    try:
        prune(bfd, keep, published)
    except OSError as e:
        log.warning("could not prune old backups: %s", type(e).__name__)
    os.close(fd)
    log.info("backup written: %s", published)
    return PublishedBackup(published, ident)


def read_verified_file(dir_fd: int, name: str, *, max_bytes: int, max_version: int,
                       want_messages_digest: bool = False,
                       expect: Optional[Identity] = None) -> Tuple[Verified, Identity]:
    """Open a file by descriptor (no symlinks), check its size BEFORE reading, verify in memory."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise BackupError(f"{name} is not a regular, single-link file owned by you")
        if expect is not None and identity(st) != expect:
            raise BackupError(f"{name} changed")
        if st.st_size > max_bytes:
            raise BackupTooLarge(f"{name} is larger than the backup limit")
        buf = _read_back(fd, st.st_size)
        verified = verify_bytes(buf, max_version=max_version, want_messages_digest=want_messages_digest)
        return verified, identity(st)
    finally:
        os.close(fd)


def existing_data_evidence(data: DataDir) -> List[str]:
    """Signs (counts only) that a missing database is a loss, not a first run."""
    names = os.listdir(data.backups_fd) if data.backups_fd is not None else []
    backups = sum(1 for n in names if BACKUP_NAME_RE.match(n))
    folders = sum(1 for n in names if PRE_RESTORE_RE.match(n))
    sidecars = sum(1 for n in data.sidecar_names if name_stat(data.fd, n) is not None)
    return [f"{count} {what}" for count, what in (
        (backups, "backup(s)"), (folders, "pre-restore folder(s)"),
        (sidecars, "leftover database sidecar file(s) (-wal, -shm or -journal)")) if count]


# ------------------------------------------------------------------ restore
@dataclass
class RestoreOutcome:
    code: int
    message: str
    pre_restore_dir: Optional[str] = None


# Failures that are reported as an outcome. Anything else (KeyboardInterrupt, MemoryError, a
# bug) gets the same rollback and is then raised again.
_EXPECTED = (BackupError, MarkerError, StorageStartupError, OSError)
_DEFERRED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _reason(e: BaseException) -> str:
    return type(e).__name__ if isinstance(e, OSError) or not isinstance(e, _EXPECTED) else str(e)


def _silent(_text: str) -> None:
    pass


class _DeferredSignals:
    """Holds SIGINT, SIGTERM and SIGHUP from the marker until the outcome has been reported.

    pthread_sigmask rather than temporary handlers: the kernel keeps the signal pending, the
    original disposition applies unchanged when it is unblocked, and there is no moment where
    a handler is missing. It applies to the calling thread; the restore commands have only one."""

    def __init__(self) -> None:
        self._old: Optional[set] = None

    def start(self) -> None:
        if self._old is None:
            self._old = signal.pthread_sigmask(signal.SIG_BLOCK, _DEFERRED)

    def stop(self) -> None:
        """A held signal is delivered here, so this must be the caller's very last step."""
        if self._old is not None:
            old, self._old = self._old, None
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _move(src_fd: int, dst_fd: int, name: str, ident: Identity, hook: Hook = None) -> None:
    """Move one file with link + unlink (never overwrites), verifying identity."""
    os.link(name, name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    _hook(hook, f"linked:{name}")
    if not name_has_identity(dst_fd, name, ident):
        raise BackupError(f"{name}: identity changed while moving")
    os.fsync(dst_fd)                                 # the new name is durable before the old one goes
    if name_has_identity(src_fd, name, ident):
        os.unlink(name, dir_fd=src_fd)
    os.fsync(src_fd)


def _unlink_if_ours(dir_fd: int, f: RecordedFile) -> None:
    if name_has_identity(dir_fd, f.name, f.ident):
        os.unlink(f.name, dir_fd=dir_fd)


def _rollback(data_fd: int, pre_fd: Optional[int], files: Sequence[RecordedFile],
              hook: Hook = None) -> List[str]:
    """Put the recorded files back. Never overwrites; returns names that could not be restored.

    Decides from identities only, so it handles a file that never moved, was linked but not
    yet unlinked, or was moved completely, and can itself be repeated after a crash."""
    left = []
    for f in reversed(files):
        in_pre = pre_fd is not None and name_has_identity(pre_fd, f.name, f.ident)
        try:
            if name_has_identity(data_fd, f.name, f.ident):
                if in_pre:                                      # a crash between link and unlink
                    os.fsync(data_fd)                           # the name we keep is durable first
                    os.unlink(f.name, dir_fd=pre_fd)
                    os.fsync(pre_fd)
            elif not in_pre or name_stat(data_fd, f.name) is not None:
                left.append(f.name)                             # lost, or created meanwhile
                continue
            else:
                _move(pre_fd, data_fd, f.name, f.ident, hook)
        except (BackupError, OSError):
            left.append(f.name)
            continue
        _hook(hook, f"rolled-back:{f.name}")
    return left


def restore_backup(db_path: str, src_path: str, *, max_bytes: int,
                   confirm: Callable[[str], bool], hook: Hook = None,
                   report: Report = _silent) -> RestoreOutcome:
    """``report`` gets the final message before the instance lock is released, and also when
    an exception (such as KeyboardInterrupt) is about to be raised again."""
    data = DataDir(db_path).open()
    lock = InstanceLock()
    signals = _DeferredSignals()
    try:
        try:
            lock.acquire(data.fd, data.db_name + ".lock")
        except StorageStartupError:
            outcome = RestoreOutcome(1, "JARVIS is running; stop it first")
        else:
            if marker_present(data.fd):
                outcome = RestoreOutcome(1, f"restore refused: {RECOVER_HINT}; nothing changed")
            else:
                outcome = _restore_locked(data, src_path, max_bytes=max_bytes, confirm=confirm,
                                          hook=hook, report=report, signals=signals)
        report(outcome.message)
        return outcome
    finally:
        try:
            lock.release()
            data.close()
        finally:
            signals.stop()


def _restore_locked(data: DataDir, src_path: str, *, max_bytes: int, confirm: Callable[[str], bool],
                    hook: Hook, report: Report, signals: _DeferredSignals) -> RestoreOutcome:
    # 2. open the backup through a descriptor only
    try:
        fd_src = os.open(src_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as e:
        return RestoreOutcome(1, f"cannot open the backup ({type(e).__name__})")
    fd_tmp: Optional[int] = None
    tmp = f".jarvis-restore-{secrets.token_hex(16)}.tmp"
    id_tmp: Optional[Identity] = None
    handed_over = False                                      # _swap_in and the marker own the temp
    try:
        st = os.fstat(fd_src)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            return RestoreOutcome(1, "the backup must be a regular, single-link file you own")
        for suffix in ("-journal", "-wal", "-shm"):
            if os.path.lexists(src_path + suffix):
                return RestoreOutcome(1, f"the backup has a {suffix} file next to it; refusing")
        if st.st_size > max_bytes:                           # before any read
            return RestoreOutcome(1, "the backup is larger than JARVIS_MAX_BACKUP_BYTES")
        id_src = identity(st)
        # 3. copy bytes through descriptors
        fd_tmp = secure_file(data.fd, tmp, "restore temp", create=True, exclusive=True)
        id_tmp = identity(os.fstat(fd_tmp))
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd_src, CHUNK)
            if not chunk:
                break
            h.update(chunk)
            _write_all(fd_tmp, memoryview(chunk))
        _hook(hook, "R1")
        st2 = os.fstat(fd_src)
        if identity(st2) != id_src or st2.st_size != st.st_size or st2.st_mtime_ns != st.st_mtime_ns:
            raise BackupError("the backup changed while it was being copied")
        os.fsync(fd_tmp)
        # 4. verify the copy in memory
        back = _read_back(fd_tmp, st.st_size)
        _hook(hook, "R2")
        if hashlib.sha256(back).hexdigest() != h.hexdigest():
            raise BackupError("copy mismatch")
        verified = verify_bytes(back, max_version=len(MIGRATIONS))
        del back
        _hook(hook, "R4")
        if not name_has_identity(data.fd, tmp, id_tmp):
            raise BackupError("the restore temp file was replaced")
        # 5. confirm
        modified = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
        if not confirm(f"Restore this backup?\n  file:     {src_path}\n"
                       f"  modified: {modified} (local time)\n"
                       f"  size:     {st.st_size} bytes ({st.st_size / 2**20:.1f} MiB)\n"
                       f"  version:  {verified.user_version}\n"
                       f"Changes made after it will be lost."):
            return RestoreOutcome(1, "restore cancelled; nothing changed")
        files = _current_files(data)
        signals.start()
        handed_over = True
    except _EXPECTED as e:
        return RestoreOutcome(1, f"restore failed: {_reason(e)}; nothing changed")
    finally:
        if not handed_over:
            _discard_temp(data, tmp, id_tmp)
        os.close(fd_src)
        if fd_tmp is not None:
            os.close(fd_tmp)
    # Steps 6–9, outside the try: _swap_in reports its own failures truthfully.
    return _swap_in(data, RecordedFile(tmp, id_tmp), files, max_bytes=max_bytes, hook=hook, report=report)


def _discard_temp(data: DataDir, tmp: str, id_tmp: Optional[Identity]) -> None:
    if id_tmp is not None:
        try:
            _unlink_if_ours(data.fd, RecordedFile(tmp, id_tmp))
        except OSError as e:
            log.warning("could not remove restore temp: %s", type(e).__name__)


def _current_files(data: DataDir) -> Tuple[RecordedFile, ...]:
    """The database and every sidecar that exists: one set, moved and put back together."""
    files = []
    for name in data.db_file_names:
        st = name_stat(data.fd, name)
        if st is None:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise BackupError(f"{name} is not a regular, single-link file owned by you")
        files.append(RecordedFile(name, identity(st)))
    return tuple(files)


def _swap_in(data: DataDir, temp: RecordedFile, files: Tuple[RecordedFile, ...], *, max_bytes: int,
             hook: Hook, report: Report) -> RestoreOutcome:
    """Marker → move the current files aside → publish (commit) → cleanup → marker removed.

    Before the commit point every exception rolls back. After it the restore is never undone:
    whatever is unfinished is left to the marker and --recover-restore."""
    pre_fd: Optional[int] = None
    pre_dir: Optional[str] = None                              # set once the folder exists
    marker_id: Optional[Identity] = None
    committed = False
    try:
        try:
            # 6. the marker first (its folder name is chosen before the folder exists)
            for _ in range(5):
                pre = f"pre-restore-{_stamp()}-{secrets.token_hex(4)}"
                marker_id = write_marker(data.fd, RestoreMarker(identity(os.fstat(data.fd)), pre,
                                                                temp, files))
                _hook(hook, "marker-written")
                try:
                    os.mkdir(pre, 0o700, dir_fd=data.backups_fd)
                except FileExistsError:
                    remove_marker(data.fd, marker_id)
                    continue
                pre_dir = os.path.join(data.backups_path, pre)
                break
            else:
                raise BackupError("could not create a pre-restore folder")
            pre_fd = os.open(pre, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                             dir_fd=data.backups_fd)
            enforce(pre_fd, "dir", "pre-restore folder")
            os.fsync(data.backups_fd)
            _hook(hook, "pre-restore-created")
            # 7. move the current files aside (link + unlink, identity-checked)
            for f in files:
                _move(data.fd, pre_fd, f.name, f.ident, hook)
                _hook(hook, f"moved:{f.name}")
            # 8. publish the restored file (never overwrites, never next to an old sidecar)
            _hook(hook, "before-publish")
            for name in data.sidecar_names:
                if name_stat(data.fd, name) is not None:
                    raise BackupError(f"{name} appeared in data/ during the restore")
            os.link(temp.name, data.db_name, src_dir_fd=data.fd, dst_dir_fd=data.fd)
            _hook(hook, "published")
            if not name_has_identity(data.fd, data.db_name, temp.ident):
                raise BackupError("the restored file was replaced")
            os.fsync(data.fd)                                  # ── COMMIT POINT
            committed = True
            _hook(hook, "after-publish")
            # 9. after the commit point: cleanup and checks are reported, never turned into a failure
            return _finish(data, temp, marker_id, pre_dir, max_bytes=max_bytes, hook=hook)
        except BaseException as e:
            if committed:
                outcome = _unfinished(data, e, pre_dir)
            else:
                try:
                    outcome = _undo(data, pre_fd, pre_dir, temp, files, marker_id, e)
                except BaseException:                          # the marker is still there
                    report(f"the restore was interrupted while it was being undone; nothing was lost. "
                           f"Run {RECOVER_COMMAND}. The pre-restore folder is {pre_dir}")
                    raise
            if isinstance(e, _EXPECTED):
                return outcome
            report(outcome.message)
            raise
    finally:
        if pre_fd is not None:
            os.close(pre_fd)


def _finish(data: DataDir, temp: RecordedFile, marker_id: Identity, pre_dir: str, *, max_bytes: int,
            hook: Hook) -> RestoreOutcome:
    """After the commit point (also used by recovery): remove the temp name, run the
    post-restore check, remove the marker last. The marker is removed whatever the check says,
    but kept if the temp name could not be removed, because then recovery still has work to do."""
    temp_removed = True
    try:
        _unlink_if_ours(data.fd, temp)
        os.fsync(data.fd)
    except OSError as e:
        temp_removed = False
        log.warning("could not remove restore temp: %s", type(e).__name__)
    _hook(hook, "temp-removed")
    version, problem = 0, None
    try:
        verified, _ = read_verified_file(data.fd, data.db_name, max_bytes=max_bytes,
                                         max_version=len(MIGRATIONS), expect=temp.ident)
        version = verified.user_version
    except (BackupError, OSError) as e:
        problem = _reason(e)
    if temp_removed:
        try:
            remove_marker(data.fd, marker_id)
        except OSError as e:
            log.warning("could not remove the restore marker: %s", type(e).__name__)
    _hook(hook, "marker-removed")
    hint = f" Cleanup is not finished: run {RECOVER_COMMAND}." if marker_present(data.fd) else ""
    if problem is not None:
        return RestoreOutcome(3, f"Restored; post-restore check reported: {problem}. "
                                 f"Previous files are in {pre_dir}.{hint}", pre_dir)
    return RestoreOutcome(3 if hint else 0, f"restored backup (version {version}); previous files "
                                            f"are in {pre_dir}.{hint}", pre_dir)


def _unfinished(data: DataDir, e: BaseException, pre_dir: Optional[str]) -> RestoreOutcome:
    hint = f" Run {RECOVER_COMMAND} to finish the cleanup." if marker_present(data.fd) else ""
    return RestoreOutcome(3, f"Restored; interrupted during cleanup ({_reason(e)}). "
                             f"Previous files are in {pre_dir}.{hint}", pre_dir)


def _undo(data: DataDir, pre_fd: Optional[int], pre_dir: Optional[str], temp: RecordedFile,
          files: Sequence[RecordedFile], marker_id: Optional[Identity],
          e: BaseException) -> RestoreOutcome:
    """Before the commit point: put everything back. The temp file and the marker are removed
    only if every original is back in place; otherwise both stay for --recover-restore."""
    left = [f.name for f in files]                             # until proven otherwise
    try:
        published = RecordedFile(data.db_name, temp.ident)
        if name_has_identity(data.fd, published.name, published.ident):
            os.unlink(published.name, dir_fd=data.fd)
            os.fsync(data.fd)
        left = _rollback(data.fd, pre_fd, files)
        if not left:
            _unlink_if_ours(data.fd, temp)
            os.fsync(data.fd)
            if marker_id is not None:
                remove_marker(data.fd, marker_id)
    except OSError as cleanup:
        log.warning("restore rollback: %s", type(cleanup).__name__)
    reason = _reason(e)
    where = f" The pre-restore folder is {pre_dir}." if pre_dir else ""
    if left:
        safe = f"Your original files are safe in {pre_dir}. " if pre_dir else ""
        return RestoreOutcome(2, f"restore failed ({reason}); rollback incomplete: {', '.join(left)} "
                                 f"already exists in data/ or changed. {safe}Nothing was overwritten. "
                                 f"Move any new file with that name out of data/, then run "
                                 f"{RECOVER_COMMAND}.", pre_dir)
    if marker_present(data.fd):
        return RestoreOutcome(2, f"restore failed ({reason}); original files are in place, but cleanup is "
                                 f"not finished: run {RECOVER_COMMAND}.{where}", pre_dir)
    if pre_dir is None:
        return RestoreOutcome(1, f"restore failed ({reason}); nothing changed")
    return RestoreOutcome(1, f"restore failed ({reason}); original files restored.{where}", pre_dir)


# ------------------------------------------------------------------ recovery
@dataclass
class _Found:
    """What an interrupted restore left behind, judged by identity only."""
    action: str                               # "finish" | "roll back" | "manual"
    problems: List[str]


def _open_pre_restore(data: DataDir, name: str) -> Optional[int]:
    """The recorded pre-restore folder, or None if it was never created."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=data.backups_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise MarkerError(f"the pre-restore folder {name} can't be opened ({type(e).__name__})") from None
    if os.fstat(fd).st_uid != os.geteuid():
        os.close(fd)
        raise MarkerError(f"the pre-restore folder {name} is owned by another user")
    return fd


def _assess(data: DataDir, pre_fd: Optional[int], m: RestoreMarker) -> _Found:
    recorded: Dict[str, Identity] = dict(m.files)
    committed = name_has_identity(data.fd, data.db_name, m.temp.ident)
    problems = []
    if name_stat(data.fd, m.temp.name) is not None and not name_has_identity(data.fd, *m.temp):
        problems.append(f"data/{m.temp.name} is not the file the restore created")
    for name in data.db_file_names:
        ident = recorded.get(name)
        in_data = ident is not None and name_has_identity(data.fd, name, ident)
        in_pre = ident is not None and pre_fd is not None and name_has_identity(pre_fd, name, ident)
        restored = committed and name == data.db_name
        if name_stat(data.fd, name) is not None and not in_data and not restored:
            problems.append(f"data/{name} is a file the restore did not record")
        if pre_fd is not None and name_stat(pre_fd, name) is not None and not in_pre:
            problems.append(f"{m.pre_restore}/{name} is a file the restore did not record")
        if ident is not None and not in_data and not in_pre:
            problems.append(f"the original {name} is in neither place")
        if committed and in_data:
            problems.append(f"the original {name} is still next to the restored database")
    return _Found("manual" if problems else "finish" if committed else "roll back", problems)


def _where_is_everything(data: DataDir, pre_fd: Optional[int], m: RestoreMarker) -> List[str]:
    pre_dir = os.path.join(data.backups_path, m.pre_restore)
    folders = [(data.path, data.fd), (data.backups_path, data.backups_fd)]
    if pre_fd is not None:
        folders.append((pre_dir, pre_fd))
    lines = []
    for what, f in [(f"original {f.name}", f) for f in m.files] + [("restored copy", m.temp)]:
        found = [os.path.join(path, name) for path, fd in folders for name in sorted(os.listdir(fd))
                 if name_has_identity(fd, name, f.ident)]
        lines.append(f"  {what}: {' and '.join(found) if found else 'NOT FOUND'}")
    lines.append(f"  pre-restore folder: {pre_dir}{'' if pre_fd is not None else ' (does not exist)'}")
    return lines


def recover_restore(db_path: str, *, max_bytes: int, confirm: Callable[[str], bool], hook: Hook = None,
                    report: Report = _silent) -> RestoreOutcome:
    """Settle an interrupted restore. 0 = done or nothing to do, 1 = refused or failed safely
    (run it again), 2 = needs manual attention. Safe to interrupt and repeat: the marker goes last."""
    probe = DataDir(db_path).open_readonly()                   # "no marker" must change nothing at all
    try:
        found = probe.fd is not None and marker_present(probe.fd)
    finally:
        probe.close()
    nothing = RestoreOutcome(0, "no interrupted restore found")
    if not found:
        report(nothing.message)
        return nothing
    try:
        data = DataDir(db_path).open(create=False)
    except MissingDataError as e:
        outcome = RestoreOutcome(2, f"recovery refused: {e}; nothing changed")
        report(outcome.message)
        return outcome
    lock = InstanceLock()
    signals = _DeferredSignals()
    pre_fd: Optional[int] = None
    try:
        try:
            lock.acquire(data.fd, data.db_name + ".lock")
        except StorageStartupError as e:
            outcome = RestoreOutcome(1, f"recovery refused: {e}; nothing changed")
            report(outcome.message)
            return outcome
        try:
            got = read_marker(data.fd, data.db_file_names)
            if got is not None:
                pre_fd = _open_pre_restore(data, got[0].pre_restore)
        except MarkerError as e:
            outcome = RestoreOutcome(2, f"recovery refused: {e}; nothing changed. See \"Damaged marker\" in "
                                        f"docs/S5_RESTORE_AND_RECOVERY.md (data/{MARKER_NAME})")
        else:
            outcome = nothing if got is None else _recover_locked(
                data, pre_fd, *got, max_bytes=max_bytes, confirm=confirm, hook=hook, report=report,
                signals=signals)
        report(outcome.message)
        return outcome
    finally:
        try:
            if pre_fd is not None:
                os.close(pre_fd)
            lock.release()
            data.close()
        finally:
            signals.stop()


def _recover_locked(data: DataDir, pre_fd: Optional[int], m: RestoreMarker, marker_id: Identity, *,
                    max_bytes: int, confirm: Callable[[str], bool], hook: Hook, report: Report,
                    signals: _DeferredSignals) -> RestoreOutcome:
    pre_dir = os.path.join(data.backups_path, m.pre_restore)
    found = _assess(data, pre_fd, m)
    if found.action == "manual":
        return RestoreOutcome(2, "\n".join(
            ["recovery refused: the files don't match what the restore recorded; nothing changed:"]
            + [f"  - {p}" for p in found.problems] + ["Where everything is:"]
            + _where_is_everything(data, pre_fd, m)), pre_dir)
    plan = ("the restored database is already in place; finish the cleanup" if found.action == "finish"
            else "put the original files back, as they were before the restore")
    if not confirm(f"An interrupted restore was found.\n  plan: {plan}\n  pre-restore folder: {pre_dir}"):
        return RestoreOutcome(1, "recovery cancelled; nothing changed")
    signals.start()
    try:
        if found.action == "finish":
            os.fsync(data.fd)                        # the crash may have come before the commit's fsync
            done = _finish(data, m.temp, marker_id, pre_dir, max_bytes=max_bytes, hook=hook)
            if marker_present(data.fd):
                return RestoreOutcome(1, f"recovery is not finished. {done.message}", pre_dir)
            return RestoreOutcome(0 if done.code == 0 else 2, f"restore completed: {done.message}", pre_dir)
        left = _rollback(data.fd, pre_fd, m.files, hook)
        if left:
            return RestoreOutcome(2, "\n".join(
                [f"recovery incomplete: {', '.join(left)} could not be put back; nothing was overwritten. "
                 f"Where everything is:"] + _where_is_everything(data, pre_fd, m)), pre_dir)
        _unlink_if_ours(data.fd, m.temp)
        os.fsync(data.fd)
        _hook(hook, "temp-removed")
        remove_marker(data.fd, marker_id)
        _hook(hook, "marker-removed")
        state = ("the original files are back in place" if any(f.name == data.db_name for f in m.files)
                 else "there was no database before the restore, and there is none now")
        return RestoreOutcome(0, f"restore rolled back: {state}. The pre-restore folder was {pre_dir}", pre_dir)
    except _EXPECTED as e:
        return RestoreOutcome(1, f"recovery failed ({_reason(e)}); nothing was lost. Run {RECOVER_COMMAND} "
                                 f"again. The pre-restore folder is {pre_dir}", pre_dir)
    except BaseException as e:
        report(f"recovery interrupted ({_reason(e)}); nothing was lost. Run {RECOVER_COMMAND} again. "
               f"The pre-restore folder is {pre_dir}")
        raise
