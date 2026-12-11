"""Append-only audit log (plan §4.5): one JSON line per tool call, refused or not.

Each line: time (UTC), request id, tool, tier, SHA-256 of the canonical arguments (never the arguments),
result code, duration, confirmation source; Tier ≥3 lines may add a short redacted action summary.
The file lives in an owner-only (0700) folder, is created 0600, opened O_APPEND|O_NOFOLLOW, never truncated.
With no folder configured (tests, in-memory database) the lines are kept in memory only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from backend.secret_scanner import redact

log = logging.getLogger("jarvis.agent")
FILE_NAME = "audit.jsonl"
MEMORY_MAX = 1000                        # lines also kept in memory; the file keeps every line (Run 8, W3)


def args_digest(args: Any) -> str:
    try:
        canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        canonical = "<unserialisable:" + type(args).__name__ + ">"
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


class AuditUnavailable(RuntimeError):
    pass


class AuditLog:
    def __init__(self, directory: Optional[str] = None, *, clock=time.time) -> None:
        self.directory = directory
        self.clock = clock
        self.memory: List[Dict[str, Any]] = []
        if directory is not None:
            self._prepare()

    def _prepare(self) -> None:
        parent, name = os.path.split(self.directory.rstrip("/"))
        pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.mkdir(name, 0o700, dir_fd=pfd)
            except FileExistsError:
                pass
            dfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
        finally:
            os.close(pfd)
        try:
            st = os.fstat(dfd)
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
                raise AuditUnavailable("audit folder must be owner-only (0700)")
        finally:
            os.close(dfd)

    def _open(self) -> int:
        dfd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(FILE_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        finally:
            os.close(dfd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
                raise AuditUnavailable("audit file must be a regular owner-only file")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def ensure_writable(self) -> None:
        """Raise ``AuditUnavailable`` if a line could not be appended now (nothing is written). The registry calls
        this BEFORE a tool runs, so an action never happens without the audit log being available (Run 8, W2)."""
        if self.directory is None:
            return
        try:
            os.close(self._open())
        except (OSError, AuditUnavailable) as e:
            log.error("audit log unavailable type=%s; the tool was not run", type(e).__name__)
            raise AuditUnavailable("audit log unavailable") from None

    def _append(self, line: str) -> None:
        fd = self._open()
        try:
            data = (line + "\n").encode("utf-8")
            if os.write(fd, data) != len(data):
                raise AuditUnavailable("short write")
        finally:
            os.close(fd)

    def record(self, *, request_id: str, tool: str, tier: Optional[int], args: Any, result_code: str,
               duration_ms: float, confirmed_by: str = "none", summary: Optional[str] = None) -> None:
        entry: Dict[str, Any] = {
            "t": datetime.fromtimestamp(self.clock(), tz=timezone.utc).isoformat(timespec="milliseconds"),
            "request_id": request_id, "tool": tool, "tier": tier, "args_digest": args_digest(args),
            "result_code": result_code, "duration_ms": int(round(duration_ms)), "confirmed_by": confirmed_by,
        }
        if summary is not None and tier is not None and tier >= 3:
            entry["summary"] = redact(summary)[0][:200]
        self.memory.append(entry)
        del self.memory[:-MEMORY_MAX]
        if self.directory is not None:
            try:
                self._append(json.dumps(entry, separators=(",", ":")))
            except (OSError, AuditUnavailable) as e:
                log.error("audit write failed type=%s", type(e).__name__)
                raise AuditUnavailable("audit write failed") from None
