"""P1 configuration: database path, backup and session settings (string-only checks)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.config import DEFAULT_DB_PATH, REPO_ROOT, ConfigError, Settings, load_settings

ROOT = Path(__file__).resolve().parent.parent


def test_defaults():
    s = load_settings({})
    assert s.db_path == DEFAULT_DB_PATH == str(REPO_ROOT / "data" / "jarvis.db")
    assert os.path.isabs(s.db_path)
    assert s.backup_keep == 5
    assert s.max_backup_bytes == 268435456
    assert s.session_idle_seconds == 1800


def test_settings_object_defaults_to_in_memory():
    assert Settings().db_path is None


@pytest.mark.parametrize("path", [
    "relative/jarvis.db", "/tmp/../tmp/jarvis.db", "/tmp//jarvis.db", ":memory:",
    "/tmp/jarvis", "/tmp/jar vis.db", "/tmp/" + "a" * 70 + ".db", "/tmp/j?x.db",
    "/tmp/j#x.db", "/tmp/j\x00.db", "/tmp/jarvis.db/",
])
def test_bad_db_paths_refused(path):
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_DB_PATH": path})


@pytest.mark.parametrize("name,value", [
    ("JARVIS_BACKUP_KEEP", "0"), ("JARVIS_BACKUP_KEEP", "51"), ("JARVIS_BACKUP_KEEP", "x"),
    ("JARVIS_MAX_BACKUP_BYTES", str(16 * 2**20 - 1)), ("JARVIS_MAX_BACKUP_BYTES", str(2 * 2**30 + 1)),
    ("JARVIS_MAX_BACKUP_BYTES", "1.5"),
    ("JARVIS_SESSION_IDLE_SECONDS", "59"), ("JARVIS_SESSION_IDLE_SECONDS", "86401"),
])
def test_out_of_range_p1_values_refused(name, value):
    with pytest.raises(ConfigError):
        load_settings({name: value})


def test_dataclass_validates_p1_fields():
    with pytest.raises(ConfigError):
        Settings(db_path="relative.db")
    with pytest.raises(ConfigError):
        Settings(max_backup_bytes=1)


def test_load_settings_touches_no_files(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("filesystem touched")
    for name in ("open", "mkdir", "stat", "lstat", "listdir"):
        monkeypatch.setattr(os, name, boom)
    s = load_settings({"JARVIS_DB_PATH": "/nonexistent/dir/jarvis.db"})
    assert s.db_path == "/nonexistent/dir/jarvis.db"


def test_check_config_output_unchanged_with_db_path():
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    env["JARVIS_DB_PATH"] = "/nonexistent/dir/jarvis.db"
    out = subprocess.run([sys.executable, "-m", "backend", "--check-config"], cwd=ROOT,
                         env=env, capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "127.0.0.1 8001"
    assert not os.path.exists("/nonexistent/dir")
