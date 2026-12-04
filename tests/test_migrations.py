"""Migration runner, ledger, identity checks, backup-before-migrate, APPLICATION_ID."""
import sqlite3

import pytest

from backend.config import Settings
from backend.storage import migrations as mig
from backend.storage.database import Database
from backend.storage.files import StorageStartupError
from backend.storage.migrations import (APPLICATION_ID, EXPECTED_OBJECTS, MIGRATIONS, Migration,
                                        MigrationError, schema_objects, validate_migrations)
from p1_support import db_path_in

pytestmark = pytest.mark.anyio

V2 = Migration(2, "add_notes", ("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL) STRICT",))
V3_BAD = Migration(3, "broken", ("CREATE TABLE more (x INTEGER) STRICT",
                                 "INSERT INTO no_such_table VALUES (1)"))


def _raw(path):
    return sqlite3.connect(path, isolation_level=None)


async def _start(path, migrations=MIGRATIONS, backup=None):
    db = Database(Settings(db_path=path), migrations=migrations, backup=backup)
    await db.start()
    return db


def test_application_id_constant():
    assert APPLICATION_ID == 1246910035 == 0x4A525653
    assert "1246910035" in MIGRATIONS[0].statements[0]
    assert sum("application_id" in s for s in MIGRATIONS[0].statements) == 1


def test_validate_migrations_rules():
    validate_migrations(MIGRATIONS + (V2,))
    with pytest.raises(MigrationError, match="application_id"):
        validate_migrations(MIGRATIONS + (Migration(2, "x", ("PRAGMA application_id = 5",)),))
    with pytest.raises(MigrationError, match="without gaps"):
        validate_migrations(MIGRATIONS + (Migration(3, "x", ("SELECT 1",)),))
    with pytest.raises(MigrationError, match="unique"):
        validate_migrations(MIGRATIONS + (Migration(2, "initial", ("SELECT 1",)),))


async def test_fresh_database(tmp_path):
    path = db_path_in(tmp_path)
    calls = []
    db = await _start(path, backup=lambda d: calls.append(1))
    await db.close()
    c = _raw(path)
    assert c.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    assert c.execute("SELECT version, name, checksum FROM schema_migrations").fetchall() == [
        (1, "initial", MIGRATIONS[0].checksum)]
    found = schema_objects(c)
    assert {k: found.get(k, set()) for k in EXPECTED_OBJECTS} == EXPECTED_OBJECTS
    assert len(found["trigger"]) == 6
    c.close()
    assert calls == []                                               # no backup for a fresh DB


async def test_second_start_changes_nothing(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    calls = []
    db = await _start(path, backup=lambda d: calls.append(1))
    assert db.user_version == 1
    await db.close()
    assert calls == []


async def test_synthetic_v2_backs_up_first_then_applies(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    order = []

    def backup(d):
        version = d._conn.execute("PRAGMA user_version").fetchone()[0]
        order.append(("backup", version))
    db = Database(Settings(db_path=path), migrations=MIGRATIONS + (V2,), backup=backup)
    await db.start()
    order.append(("done", db.user_version))
    await db.close()
    assert order == [("backup", 1), ("done", 2)]


async def test_failing_v3_rolls_back_to_exact_v2(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    await (await _start(path, MIGRATIONS + (V2,), backup=lambda d: None)).close()
    with pytest.raises(StorageStartupError, match="migration 3"):
        await _start(path, MIGRATIONS + (V2, V3_BAD), backup=lambda d: None)
    c = _raw(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 2
    assert [r[0] for r in c.execute("SELECT version FROM schema_migrations")] == [1, 2]
    assert "more" not in schema_objects(c)["table"]
    c.close()


async def test_backup_failure_prevents_migration(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()

    def failing(d):
        raise RuntimeError("disk full")
    with pytest.raises(Exception):
        await _start(path, MIGRATIONS + (V2,), backup=failing)
    c = _raw(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    c.close()


def test_runner_refuses_to_migrate_existing_data_without_backup():
    c = sqlite3.connect(":memory:", isolation_level=None)
    mig.run_migrations(c, MIGRATIONS, 0, None)                       # fresh: allowed
    with pytest.raises(MigrationError, match="backup is required"):
        mig.run_migrations(c, MIGRATIONS + (V2,), 1, None)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1
    c.close()


async def test_file_database_backs_up_by_default_before_migrating(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    db = Database(Settings(db_path=path), migrations=MIGRATIONS + (V2,))
    await db.start()
    await db.close()
    import os
    backups = [n for n in os.listdir(os.path.join(os.path.dirname(path), "backups"))
               if n.startswith("jarvis-") and "-v1-" in n]
    assert len(backups) == 1 and db.user_version == 2


async def test_newer_database_refused(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path, MIGRATIONS + (V2,))).close()          # fresh: no backup needed
    with pytest.raises(StorageStartupError, match="newer JARVIS"):
        await _start(path)


@pytest.mark.parametrize("tamper", [
    "UPDATE schema_migrations SET checksum = replace(checksum, substr(checksum,1,1), 'x')",
    "DELETE FROM schema_migrations",
    "INSERT INTO schema_migrations VALUES (7, 'ghost', '" + "0" * 64 + "', 1)",
])
async def test_ledger_mismatch_refused(tmp_path, tamper):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    c = _raw(path)
    if "replace" in tamper:
        c.execute("UPDATE schema_migrations SET checksum = ?", ("f" * 64,))
    else:
        c.execute(tamper)
    c.close()
    with pytest.raises(StorageStartupError, match="ledger"):
        await _start(path)


async def test_foreign_application_id_refused(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    c = _raw(path)
    c.execute("PRAGMA application_id = 7")
    c.close()
    with pytest.raises(StorageStartupError, match="not a JARVIS database"):
        await _start(path)


async def test_foreign_key_violation_refused(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    c = _raw(path)
    c.execute("PRAGMA foreign_keys = OFF")
    c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
              "VALUES (?, 'user', 'orphan', 1)", ("9" * 32,))
    c.close()
    with pytest.raises(StorageStartupError, match="foreign key"):
        await _start(path)


async def test_post_migration_check_failure_is_reported_as_applied(tmp_path):
    class Flaky(Database):
        def _quick_check_ok(self, c):
            return False
    path = db_path_in(tmp_path)
    db = Flaky(Settings(db_path=path))
    with pytest.raises(StorageStartupError, match="migration 1 applied; post-migration check failed"):
        await db.start()
    c = _raw(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 1       # migration stayed committed
    c.close()


async def test_unexpected_schema_refused(tmp_path):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    c = _raw(path)
    c.execute("CREATE TRIGGER sneaky AFTER DELETE ON messages BEGIN SELECT 1; END")
    c.close()
    with pytest.raises(StorageStartupError, match="unexpected database schema"):
        await _start(path)


async def test_incomplete_conversations_counted_and_warned(tmp_path, jarvis_logs):
    path = db_path_in(tmp_path)
    await (await _start(path)).close()
    c = _raw(path)
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("INSERT INTO conversations VALUES (?, 't', 1, 1)", ("a" * 32,))
    c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
              "VALUES (?, 'user', 'unanswered', 1)", ("a" * 32,))
    c.close()
    db = await _start(path)
    assert db.incomplete_conversations == 1
    await db.close()
    assert "repair-incomplete" in jarvis_logs.text and "unanswered" in jarvis_logs.text
