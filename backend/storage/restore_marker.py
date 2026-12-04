"""The restore marker: ``data/.restore-in-progress.json`` (docs/S5_RESTORE_AND_RECOVERY.md).

It is written and fsynced before a restore moves anything, and removed last. While it
exists JARVIS refuses to start and ``--recover-restore`` decides, from file identities
alone, whether to finish the restore or put the original files back.

The marker is untrusted input: it is opened without following symlinks, must be a small
regular single-link file owned by the current user, and every name in it must be one this
restore code could have written (so there are no path separators).
"""
from __future__ import annotations

import json
import os
import re
import stat
from typing import Any, NamedTuple, Optional, Sequence, Tuple

from backend.storage.files import (Identity, StorageStartupError, identity, name_has_identity,
                                   name_stat, secure_file)

MARKER_NAME = ".restore-in-progress.json"
MARKER_VERSION = 1
MARKER_MAX_BYTES = 4096
PRE_RESTORE_RE = re.compile(r"^pre-restore-\d{8}T\d{6}\.\d{6}Z-[0-9a-f]{8}$")
RESTORE_TEMP_RE = re.compile(r"^\.jarvis-restore-[0-9a-f]{32}\.tmp$")
RECOVER_COMMAND = "python -m backend --recover-restore"
RECOVER_HINT = f"an interrupted restore was found; run {RECOVER_COMMAND}"


class MarkerError(RuntimeError):
    """The marker can't be trusted or used. Nothing was changed."""


class InterruptedRestoreError(StorageStartupError):
    def __init__(self) -> None:
        super().__init__(RECOVER_HINT)


class RecordedFile(NamedTuple):
    name: str
    ident: Identity


class RestoreMarker(NamedTuple):
    data_dir: Identity                       # the data folder itself (see read_marker)
    pre_restore: str                         # folder name inside data/backups
    temp: RecordedFile                       # the verified copy that becomes the database
    files: Tuple[RecordedFile, ...]          # the current database files, as they were


def marker_present(data_fd: int) -> bool:
    """Any object with the marker's name counts, whatever its type."""
    return name_stat(data_fd, MARKER_NAME) is not None


def _encode(m: RestoreMarker) -> bytes:
    def rec(f: RecordedFile) -> dict:
        return {"name": f.name, "dev": f.ident.dev, "ino": f.ident.ino}
    return json.dumps({"version": MARKER_VERSION, "data_dir": {"dev": m.data_dir.dev,
                                                               "ino": m.data_dir.ino},
                       "pre_restore": m.pre_restore, "temp": rec(m.temp),
                       "files": [rec(f) for f in m.files]}).encode("ascii")


def write_marker(data_fd: int, marker: RestoreMarker) -> Identity:
    """Create the marker exclusively and make it durable (file, then folder). On any failure
    it is removed again and the error is raised, so the caller can abort with nothing changed."""
    raw = _encode(marker)
    if len(raw) > MARKER_MAX_BYTES:
        raise MarkerError("the restore marker is too large")
    fd = secure_file(data_fd, MARKER_NAME, f"data/{MARKER_NAME}", create=True, exclusive=True)
    ident = identity(os.fstat(fd))
    try:
        off = 0
        while off < len(raw):
            off += os.write(fd, raw[off:])
        os.fsync(fd)
        os.fsync(data_fd)
    except BaseException:
        if name_has_identity(data_fd, MARKER_NAME, ident):
            os.unlink(MARKER_NAME, dir_fd=data_fd)
        raise
    finally:
        os.close(fd)
    return ident


def remove_marker(data_fd: int, ident: Identity) -> None:
    """Always the last step. Only the marker we wrote or read is ever removed."""
    if name_has_identity(data_fd, MARKER_NAME, ident):
        os.unlink(MARKER_NAME, dir_fd=data_fd)
    os.fsync(data_fd)


# ------------------------------------------------------------------ reading
def _int(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 2**64:
        raise MarkerError("the restore marker has an invalid file identity")
    return value


def _ident(obj: Any, keys: Sequence[str]) -> Identity:
    if type(obj) is not dict or set(obj) != set(keys):
        raise MarkerError("the restore marker has an unexpected structure")
    return Identity(_int(obj["dev"]), _int(obj["ino"]))


def _recorded(obj: Any) -> RecordedFile:
    ident = _ident(obj, ("name", "dev", "ino"))
    if type(obj["name"]) is not str:
        raise MarkerError("the restore marker has an unexpected structure")
    return RecordedFile(obj["name"], ident)


def _decode(raw: bytes, db_file_names: Sequence[str]) -> RestoreMarker:
    try:
        obj = json.loads(raw.decode("ascii"))
    except (ValueError, RecursionError):
        raise MarkerError("the restore marker is not valid JSON") from None
    if type(obj) is not dict or type(obj.get("version")) is not int or obj["version"] != MARKER_VERSION:
        raise MarkerError("the restore marker has an unknown version")
    if set(obj) != {"version", "data_dir", "pre_restore", "temp", "files"} or type(obj["files"]) is not list:
        raise MarkerError("the restore marker has an unexpected structure")
    m = RestoreMarker(_ident(obj["data_dir"], ("dev", "ino")), obj["pre_restore"],
                      _recorded(obj["temp"]), tuple(_recorded(f) for f in obj["files"]))
    names = [f.name for f in m.files]
    if (type(m.pre_restore) is not str or not PRE_RESTORE_RE.fullmatch(m.pre_restore)
            or not RESTORE_TEMP_RE.fullmatch(m.temp.name)
            or len(set(names)) != len(names) or not set(names) <= set(db_file_names)):
        raise MarkerError("the restore marker contains an unexpected file name")
    idents = [f.ident for f in m.files] + [m.temp.ident]
    if len(set(idents)) != len(idents) or any(i.dev != m.data_dir.dev for i in idents):
        raise MarkerError("the restore marker has an invalid file identity")
    return m


def read_marker(data_fd: int, db_file_names: Sequence[str]) -> Optional[Tuple[RestoreMarker, Identity]]:
    """The validated marker and its own identity, or None if there is none. Changes nothing.

    macOS may give the same volume a different device number after a reboot. If this is still
    the recorded data folder (same inode), recorded device numbers are translated to today's."""
    if not marker_present(data_fd):
        return None
    try:
        fd = os.open(MARKER_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=data_fd)
    except OSError as e:
        raise MarkerError(f"the restore marker can't be opened ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise MarkerError("the restore marker is not a regular, single-link file owned by you")
        if st.st_size > MARKER_MAX_BYTES:
            raise MarkerError("the restore marker is too large")
        raw = os.read(fd, MARKER_MAX_BYTES + 1)
    except OSError as e:
        raise MarkerError(f"the restore marker can't be read ({type(e).__name__})") from None
    finally:
        os.close(fd)
    if len(raw) > MARKER_MAX_BYTES:
        raise MarkerError("the restore marker is too large")
    m = _decode(raw, db_file_names)
    here = identity(os.fstat(data_fd))
    if here.ino == m.data_dir.ino and here.dev != m.data_dir.dev:
        def now(f: RecordedFile) -> RecordedFile:
            return RecordedFile(f.name, Identity(here.dev, f.ident.ino))
        m = m._replace(data_dir=here, temp=now(m.temp), files=tuple(now(f) for f in m.files))
    return m, identity(st)
