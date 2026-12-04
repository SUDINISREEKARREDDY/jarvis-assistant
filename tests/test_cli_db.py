"""python -m backend --check-db / --backup-db / --restore-backup / --repair-incomplete."""
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.config import Settings
from backend.storage import commands
from backend.storage.database import Database
from p1_support import db_path_in

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parent.parent


def _run_cli(path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    env["JARVIS_DB_PATH"] = path
    return subprocess.run([sys.executable, "-m", "backend", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


async def _make(path):
    db = Database(Settings(db_path=path))
    await db.start()
    await db.close()


def _read(p):
    with open(p, "rb") as f:
        return f.read()


async def test_check_db_is_read_only(tmp_path):
    path = db_path_in(tmp_path)
    await _make(path)
    before = _read(path)
    listing = sorted(os.listdir(os.path.dirname(path)))
    done = _run_cli(path, "--check-db")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "application_id: 1246910035" in done.stdout and "integrity: ok" in done.stdout
    assert "acl: none" in done.stdout
    assert _read(path) == before
    assert sorted(os.listdir(os.path.dirname(path))) == listing        # no WAL/SHM created


def test_check_db_without_database(tmp_path):
    out = io.StringIO()
    assert commands.check_db(Settings(db_path=db_path_in(tmp_path)), out) == 0
    assert "no database yet" in out.getvalue()


async def test_check_db_reports_corruption(tmp_path):
    path = db_path_in(tmp_path)
    await _make(path)
    with open(path, "r+b") as f:
        f.seek(4096)
        f.write(b"\xff")
    out = io.StringIO()
    assert commands.check_db(Settings(db_path=path), out) == 1
    assert "corrupt" in out.getvalue() or "integrity" in out.getvalue()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACLs")
async def test_check_db_reports_acl(tmp_path):
    path = db_path_in(tmp_path)
    await _make(path)
    # Test-only ACL on a temporary copy of JARVIS data; JARVIS itself never changes ACLs.
    subprocess.run(["/bin/chmod", "+a", "everyone allow read", path], check=True)
    out = io.StringIO()
    assert commands.check_db(Settings(db_path=path), out) == 4
    assert "acl jarvis.db: PRESENT" in out.getvalue()


async def test_backup_db_writes_exactly_one(tmp_path):
    path = db_path_in(tmp_path)
    await _make(path)
    done = _run_cli(path, "--backup-db")
    assert done.returncode == 0 and "backup written: jarvis-" in done.stdout
    assert len([n for n in os.listdir(os.path.join(os.path.dirname(path), "backups"))
                if n.startswith("jarvis-")]) == 1


async def test_backup_db_refused_while_running(tmp_path):
    path = db_path_in(tmp_path)
    db = Database(Settings(db_path=path))
    await db.start()
    try:
        done = _run_cli(path, "--backup-db")
        assert done.returncode == 1 and "another JARVIS instance" in done.stdout
    finally:
        await db.close()


async def test_restore_cli_requires_confirmation(tmp_path):
    path = db_path_in(tmp_path)
    await _make(path)
    assert _run_cli(path, "--backup-db").returncode == 0
    bdir = os.path.join(os.path.dirname(path), "backups")
    src = os.path.join(bdir, [n for n in os.listdir(bdir) if n.startswith("jarvis-")][0])
    no = _run_cli(path, "--restore-backup", src)                       # stdin is not a TTY
    assert no.returncode == 1 and "cancelled" in no.stdout
    yes = _run_cli(path, "--restore-backup", src, "--yes")
    assert yes.returncode == 0 and "restored backup" in yes.stdout


async def test_repair_cli_nothing_to_do(tmp_path):
    path = db_path_in(tmp_path)
    await _make(path)
    done = _run_cli(path, "--repair-incomplete", "--yes")
    assert done.returncode == 0 and "nothing to repair" in done.stdout
    assert [n for n in os.listdir(os.path.join(os.path.dirname(path), "backups"))
            if n.startswith("jarvis-")] == []                            # no backup when nothing to do


def test_flags_are_mutually_exclusive(tmp_path):
    done = _run_cli(db_path_in(tmp_path), "--check-db", "--backup-db")
    assert done.returncode == 2
