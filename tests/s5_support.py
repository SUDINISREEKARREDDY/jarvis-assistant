"""Helpers for the S5 restore/recovery tests (not collected as tests)."""
from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path

from backend.config import Settings
from backend.secret_scanner import redact
from backend.storage import repositories as repo
from backend.storage.backup import PRE_RESTORE_RE, make_backup
from backend.storage.database import Database
from backend.storage.files import SIDECAR_SUFFIXES

ROOT = Path(__file__).resolve().parent.parent
YES = lambda q: True        # noqa: E731
NO = lambda q: False        # noqa: E731
MARKER = ".restore-in-progress.json"


def turn(i):
    return repo.SavedTurn(redact(f"question {i}")[0], redact(f"answer {i}")[0], False, False,
                          "qwen3:4b", "stop", 1, 1, 10 + i, 11 + i)


def read(p):
    with open(p, "rb") as f:
        return f.read()


def write(p, data):
    with open(p, "wb") as f:
        f.write(data)
    os.chmod(p, 0o600)


def sha(p):
    return hashlib.sha256(read(p)).hexdigest()


def ident(p):
    st = os.lstat(p)
    return st.st_dev, st.st_ino


def data_dir(path):
    return os.path.dirname(path)


def backups_dir(path):
    return os.path.join(data_dir(path), "backups")


def pre_dirs(path):
    return [os.path.join(backups_dir(path), n) for n in sorted(os.listdir(backups_dir(path)))
            if PRE_RESTORE_RE.match(n)]


def temps(path):
    return [n for n in os.listdir(data_dir(path)) if n.endswith(".tmp")]


def snapshot(root):
    """Everything --check-db must not change: names, types, modes, inodes, mtimes, sizes, links."""
    out = {}
    for base, dirs, files in os.walk(root):
        for name in [""] + dirs + files:
            p = os.path.join(base, name) if name else base
            st = os.lstat(p)
            out[os.path.relpath(p, root)] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_ino,
                                             st.st_mtime_ns, st.st_size, st.st_nlink)
    return out


async def _build(path, conversations_after):
    db = Database(Settings(db_path=path))
    await db.start()
    await db.run(repo.save_session, "a" * 32, None, False, "in backup", [turn(1)], 50)
    name = await db.run(lambda c: make_backup(c, db.data, max_bytes=2**30, keep=5))
    for n in range(conversations_after):
        await db.run(repo.save_session, f"{n:032x}", None, False, "after backup", [turn(2)], 60)
    await db.close()
    return os.path.join(backups_dir(path), str(name))


def build(path, *, conversations_after=1, sidecars=()):
    """A database with 1 + ``conversations_after`` conversations, and a backup with 1.

    Planted sidecars start with a zero byte, so SQLite ignores them afterwards."""
    src = asyncio.run(_build(path, conversations_after))
    for suffix in sidecars:
        write(path + suffix, b"\0" * 64 + f"old {suffix}".encode())
    return src


async def _start_and_count(path):
    db = Database(Settings(db_path=path))
    await db.start()
    try:
        return await db.run(lambda c: c.execute("SELECT count(*) FROM conversations").fetchone()[0])
    finally:
        await db.close()


def start_and_count(path):
    return asyncio.run(_start_and_count(path))


def db_files(path):
    """{name: (identity, sha256)} for the database and every sidecar that exists."""
    return {os.path.basename(p): (ident(p), sha(p))
            for p in (path, *(path + s for s in SIDECAR_SUFFIXES)) if os.path.lexists(p)}


_RUN = r"""
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from backend.storage import backup as bk
what, path, src, stage, action = sys.argv[2:7]
def hook(s):
    if s == stage:
        if action == "exit": os._exit(9)
        signal.raise_signal(getattr(signal, action))
def report(text): print(text, flush=True)
if what == "restore":
    out = bk.restore_backup(path, src, max_bytes=2**30, confirm=lambda q: True, hook=hook, report=report)
else:
    out = bk.recover_restore(path, max_bytes=2**30, confirm=lambda q: True, hook=hook, report=report)
sys.exit(out.code)
"""


def run_with_hook(what, path, src, stage, action="exit"):
    """Run a restore or recovery in its own process and crash (or signal it) at ``stage``."""
    return subprocess.run([sys.executable, "-I", "-c", _RUN, str(ROOT), what, path, src, stage, action],
                          capture_output=True, text=True, timeout=60)


def run_cli(path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    env["JARVIS_DB_PATH"] = path
    return subprocess.run([sys.executable, "-m", "backend", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
