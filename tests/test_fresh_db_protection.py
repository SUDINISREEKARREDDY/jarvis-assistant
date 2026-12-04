"""A missing database is only recreated when it looks like a first run; --init-new-db (S5)."""
import io
import os

import pytest

from backend.config import Settings
from backend.storage import commands
from backend.storage.files import SIDECAR_SUFFIXES, StorageStartupError
from p1_support import db_path_in, mode
from s5_support import (MARKER, NO, YES, backups_dir, build, data_dir, read, run_cli, snapshot,
                        start_and_count, write)

PRE = "pre-restore-20261124T000000.000000Z-aaaaaaaa"


def _empty_layout(path):
    os.makedirs(backups_dir(path), mode=0o700)
    os.chmod(data_dir(path), 0o700)


def _plant(path, what):
    _empty_layout(path)
    if what == "backup":
        write(os.path.join(backups_dir(path), "jarvis-20261124T000000.000000Z-v1-aaaaaaaa.db"), b"x")
    elif what == "pre-restore":
        os.mkdir(os.path.join(backups_dir(path), PRE), 0o700)
    elif what == "marker":
        write(os.path.join(data_dir(path), MARKER), b"{}")
    else:
        write(path + what, b"old")


def _files(path):
    """Everything except the lock file, which startup creates before it looks at anything."""
    return {k: v for k, v in snapshot(data_dir(path)).items() if k not in (".", "jarvis.db.lock")}


def _init(path, confirm=YES):
    out = io.StringIO()
    return commands.init_new_db(Settings(db_path=path), confirm, out), out.getvalue()


@pytest.mark.parametrize("what", ["backup", "pre-restore", "marker", *SIDECAR_SUFFIXES])
def test_startup_refuses_to_replace_a_lost_database(tmp_path, what):
    path = db_path_in(tmp_path)
    _plant(path, what)
    before = _files(path)
    with pytest.raises(StorageStartupError) as e:
        start_and_count(path)
    message = str(e.value)
    if what == "marker":
        assert "--recover-restore" in message
    else:
        assert "--restore-backup PATH" in message and "--init-new-db" in message
        assert {"backup": "1 backup(s)", "pre-restore": "1 pre-restore folder(s)"}.get(
            what, "1 leftover database sidecar file(s)") in message
        assert "aaaaaaaa" not in message                          # counts only
    assert _files(path) == before and not os.path.exists(path)


def test_deleted_database_is_not_silently_replaced(tmp_path):
    path = db_path_in(tmp_path)
    src = build(path)
    os.unlink(path)
    with pytest.raises(StorageStartupError, match="database file is missing"):
        start_and_count(path)
    assert run_cli(path, "--restore-backup", src, "--yes").returncode == 0      # the way back
    assert start_and_count(path) == 1


def test_first_run_still_creates_the_database(tmp_path):
    path = db_path_in(tmp_path)
    assert start_and_count(path) == 0 and mode(path) == 0o600
    other = db_path_in(tmp_path, "other")
    _empty_layout(other)                                          # empty folders are not evidence
    write(os.path.join(data_dir(other), ".gitkeep"), b"")
    write(os.path.join(backups_dir(other), "notes.txt"), b"not a backup")
    assert start_and_count(other) == 0


def test_init_new_db_keeps_every_backup(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    os.mkdir(os.path.join(backups_dir(path), PRE), 0o700)
    os.unlink(path)
    before = snapshot(backups_dir(path))
    code, out = _init(path)
    assert code == 0 and "new database created (version 1)" in out
    assert snapshot(backups_dir(path)) == before
    assert start_and_count(path) == 0                             # normal startup works from now on


def test_init_new_db_on_a_first_run(tmp_path):
    path = db_path_in(tmp_path)
    assert _init(path)[0] == 0 and start_and_count(path) == 0


def test_init_new_db_needs_confirmation(tmp_path, monkeypatch):
    path = db_path_in(tmp_path)
    _plant(path, "backup")
    before = snapshot(data_dir(path))
    code, out = _init(path, NO)
    assert code == 1 and "cancelled; nothing changed" in out
    no_tty = run_cli(path, "--init-new-db")
    assert no_tty.returncode == 1 and "cancelled" in no_tty.stdout
    monkeypatch.setattr(commands.sys, "stdin", type("Tty", (), {"isatty": lambda self: True})())
    for answer in ("yes", "new", "new database!", ""):
        monkeypatch.setattr("builtins.input", lambda q, a=answer: a)
        assert _init(path, commands.tty_confirm("new database"))[0] == 1
    assert snapshot(data_dir(path)) == before
    monkeypatch.setattr("builtins.input", lambda q: "new database")
    assert _init(path, commands.tty_confirm("new database"))[0] == 0


def test_init_new_db_refused_when_a_database_or_marker_exists(tmp_path):
    path = db_path_in(tmp_path)
    build(path)
    before = snapshot(data_dir(path))
    code, out = _init(path, lambda q: pytest.fail("must not ask"))
    assert code == 1 and "a database already exists" in out
    assert snapshot(data_dir(path)) == before
    other = db_path_in(tmp_path, "other")
    _plant(other, "marker")
    before = snapshot(data_dir(other))
    code, out = _init(other, lambda q: pytest.fail("must not ask"))
    assert code == 1 and "--recover-restore" in out
    assert snapshot(data_dir(other)) == before


@pytest.mark.parametrize("suffix", SIDECAR_SUFFIXES)
def test_init_new_db_never_lets_sqlite_delete_an_orphan_sidecar(tmp_path, suffix):
    """SQLite deletes or overwrites an old -wal/-journal next to a new, empty database."""
    path = db_path_in(tmp_path)
    _plant(path, suffix)
    code, out = _init(path)
    assert code == 1 and f"jarvis.db{suffix}" in out and "move them out" in out
    assert read(path + suffix) == b"old" and not os.path.exists(path)
    os.rename(path + suffix, os.path.join(tmp_path, "kept"))
    assert _init(path)[0] == 0


def test_new_flags_are_mutually_exclusive(tmp_path):
    path = db_path_in(tmp_path)
    for flags in (("--init-new-db", "--recover-restore"), ("--init-new-db", "--check-db"),
                  ("--recover-restore", "--restore-backup", "x")):
        assert run_cli(path, *flags).returncode == 2
    assert not os.path.exists(data_dir(path))


def test_empty_restore_path_is_not_a_server_start(tmp_path):
    done = run_cli(db_path_in(tmp_path), "--restore-backup", "")
    assert done.returncode == 1 and "cannot open the backup" in done.stdout
