"""Helpers for P1 tests (not collected as tests: the name doesn't start with test_).

P0's conftest.py is intentionally untouched; P1 tests use its fixtures
(``fake_ollama``, ``make_client``, ``jarvis_logs``) plus these helpers.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterator


def real_dir(tmp_path: Path) -> Path:
    """tmp_path with symlinks resolved (/var -> /private/var on macOS)."""
    return Path(os.path.realpath(tmp_path))


def db_path_in(tmp_path: Path, sub: str = "data") -> str:
    return str(real_dir(tmp_path) / sub / "jarvis.db")


@contextlib.contextmanager
def umask(value: int) -> Iterator[None]:
    old = os.umask(value)
    try:
        yield
    finally:
        os.umask(old)


def mode(path: Path) -> int:
    return os.lstat(path).st_mode & 0o7777


def other_process_can_lock(lock_path: str) -> bool:
    """Try an exclusive non-blocking flock from a separate process (no script file)."""
    code = ("import fcntl,os,sys\n"
            "fd=os.open(sys.argv[1], os.O_RDWR)\n"
            "try:\n    fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept BlockingIOError:\n    sys.exit(3)\n"
            "sys.exit(0)\n")
    done = subprocess.run([sys.executable, "-I", "-c", code, lock_path], timeout=15)
    assert done.returncode in (0, 3), done.returncode
    return done.returncode == 0
