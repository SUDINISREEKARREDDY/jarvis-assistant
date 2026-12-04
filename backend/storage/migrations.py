"""Schema migrations (design §3, §4.3, §4.4).

* Forward-only. Each migration runs in its own BEGIN IMMEDIATE transaction; any
  failure rolls back DDL, the ledger row, user_version and application_id.
* The ledger (schema_migrations) stores each applied migration's checksum;
  startup refuses a database whose ledger does not match this code.
* APPLICATION_ID identifies a JARVIS database and never changes: only
  migration 0001 may set it (checked when this module is imported).
* Limits embedded in the schema come from backend.limits.
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Sequence, Set, Tuple

from backend.limits import CONTENT_MAX_CHARS, MAX_MEMORIES, MEMORY_MAX_CHARS, TITLE_MAX_CHARS

log = logging.getLogger("jarvis.storage")

APPLICATION_ID = 0x4A525653            # 1246910035, "JRVS"; never changes


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: Tuple[str, ...]

    @property
    def checksum(self) -> str:
        return hashlib.sha256("\n;\n".join(self.statements).encode("utf-8")).hexdigest()


_ID_CHECK = "length({c}) = 32 AND {c} NOT GLOB '*[^0-9a-f]*'"

SCHEMA_0001: Tuple[str, ...] = (
    f"PRAGMA application_id = {APPLICATION_ID}",
    """CREATE TABLE schema_migrations (
  version     INTEGER NOT NULL PRIMARY KEY CHECK (version > 0),
  name        TEXT    NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
  checksum    TEXT    NOT NULL CHECK (length(checksum) = 64 AND checksum NOT GLOB '*[^0-9a-f]*'),
  applied_at  INTEGER NOT NULL CHECK (applied_at > 0)
) STRICT""",
    f"""CREATE TABLE conversations (
  id          TEXT    NOT NULL PRIMARY KEY CHECK ({_ID_CHECK.format(c='id')}),
  title       TEXT    NOT NULL
                      CHECK (length(title) BETWEEN 1 AND {TITLE_MAX_CHARS}
                             AND length(trim(title)) > 0
                             AND instr(title, char(10)) = 0
                             AND instr(title, char(13)) = 0),
  created_at  INTEGER NOT NULL CHECK (created_at > 0),
  updated_at  INTEGER NOT NULL CHECK (updated_at >= created_at)
) STRICT""",
    "CREATE INDEX conversations_by_recent ON conversations (updated_at DESC, id DESC)",
    f"""CREATE TABLE messages (
  id                 INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
  conversation_id    TEXT    NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
  role               TEXT    NOT NULL CHECK (role IN ('user', 'assistant')),
  content            TEXT    NOT NULL CHECK (length(content) BETWEEN 1 AND {CONTENT_MAX_CHARS}),
  created_at         INTEGER NOT NULL CHECK (created_at > 0),
  model              TEXT    CHECK (model IS NULL OR length(model) BETWEEN 1 AND 128),
  finish_reason      TEXT    CHECK (finish_reason IS NULL OR finish_reason IN ('stop', 'length')),
  prompt_tokens      INTEGER CHECK (prompt_tokens IS NULL OR prompt_tokens >= 0),
  completion_tokens  INTEGER CHECK (completion_tokens IS NULL OR completion_tokens >= 0),
  redacted           INTEGER NOT NULL DEFAULT 0 CHECK (redacted IN (0, 1)),
  CHECK ((role = 'assistant') = (model IS NOT NULL)),
  CHECK (role = 'assistant'
         OR (finish_reason IS NULL AND prompt_tokens IS NULL AND completion_tokens IS NULL))
) STRICT""",
    "CREATE INDEX messages_by_conversation ON messages (conversation_id, id)",
    f"""CREATE TABLE memories (
  id          TEXT    NOT NULL PRIMARY KEY CHECK ({_ID_CHECK.format(c='id')}),
  content     TEXT    NOT NULL UNIQUE
                      CHECK (length(content) BETWEEN 1 AND {MEMORY_MAX_CHARS}
                             AND length(trim(content)) > 0
                             AND instr(content, char(10)) = 0
                             AND instr(content, char(13)) = 0),
  created_at  INTEGER NOT NULL CHECK (created_at > 0),
  updated_at  INTEGER NOT NULL CHECK (updated_at >= created_at)
) STRICT""",
    "CREATE INDEX memories_by_created ON memories (created_at, id)",
    """CREATE TRIGGER conversations_keys_immutable
BEFORE UPDATE OF id, created_at ON conversations
WHEN NEW.id IS NOT OLD.id OR NEW.created_at IS NOT OLD.created_at
BEGIN
  SELECT RAISE(ABORT, 'conversations.id and created_at are immutable');
END""",
    """CREATE TRIGGER messages_append_only
BEFORE UPDATE ON messages
BEGIN
  SELECT RAISE(ABORT, 'messages are append-only');
END""",
    """CREATE TRIGGER messages_alternate_roles
BEFORE INSERT ON messages
BEGIN
  SELECT RAISE(ABORT, 'messages must alternate user/assistant, starting with user')
  WHERE (NEW.role = 'user' AND
         COALESCE((SELECT role FROM messages WHERE conversation_id = NEW.conversation_id
                   ORDER BY id DESC LIMIT 1), 'assistant') <> 'assistant')
     OR (NEW.role = 'assistant' AND
         COALESCE((SELECT role FROM messages WHERE conversation_id = NEW.conversation_id
                   ORDER BY id DESC LIMIT 1), '') <> 'user');
END""",
    """CREATE TRIGGER messages_touch_conversation
AFTER INSERT ON messages
BEGIN
  UPDATE conversations SET updated_at = max(updated_at, NEW.created_at)
  WHERE id = NEW.conversation_id;
END""",
    """CREATE TRIGGER memories_keys_immutable
BEFORE UPDATE OF id, created_at ON memories
WHEN NEW.id IS NOT OLD.id OR NEW.created_at IS NOT OLD.created_at
BEGIN
  SELECT RAISE(ABORT, 'memories.id and created_at are immutable');
END""",
    f"""CREATE TRIGGER memories_max_count
BEFORE INSERT ON memories
WHEN (SELECT count(*) FROM memories) >= {MAX_MEMORIES}
BEGIN
  SELECT RAISE(ABORT, 'memory count limit reached');
END""",
)

MIGRATIONS: Tuple[Migration, ...] = (Migration(1, "initial", SCHEMA_0001),)

# Objects that must exist after the latest migration (sqlite_* internals excluded).
EXPECTED_OBJECTS: Dict[str, Set[str]] = {
    "table": {"schema_migrations", "conversations", "messages", "memories"},
    "index": {"conversations_by_recent", "messages_by_conversation", "memories_by_created"},
    "trigger": {"conversations_keys_immutable", "messages_append_only", "messages_alternate_roles",
                "messages_touch_conversation", "memories_keys_immutable", "memories_max_count"},
}


def validate_migrations(migrations: Sequence[Migration]) -> None:
    """Versions 1..n with no gaps, unique names, application_id only in version 1."""
    for i, m in enumerate(migrations, start=1):
        if m.version != i:
            raise MigrationError(f"migration versions must be 1..n without gaps (got {m.version})")
        if m.version != 1 and any("application_id" in s.lower() for s in m.statements):
            raise MigrationError(f"migration {m.version} must not change application_id")
    if len({m.name for m in migrations}) != len(migrations):
        raise MigrationError("migration names must be unique")


validate_migrations(MIGRATIONS)


def schema_objects(conn: sqlite3.Connection) -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {"table": set(), "index": set(), "trigger": set(), "view": set()}
    for kind, name in conn.execute("SELECT type, name FROM sqlite_schema"):
        if not name.startswith("sqlite_"):
            out.setdefault(kind, set()).add(name)
    return out


def verify_ledger(conn: sqlite3.Connection, migrations: Sequence[Migration], user_version: int) -> None:
    if user_version == 0:
        return
    try:
        rows = conn.execute("SELECT version, name, checksum FROM schema_migrations "
                            "ORDER BY version").fetchall()
    except sqlite3.Error:
        raise MigrationError("the migration ledger is missing") from None
    expected = [(m.version, m.name, m.checksum) for m in migrations[:user_version]]
    if [tuple(r) for r in rows] != expected:
        raise MigrationError("the migration ledger does not match this version of JARVIS")


BackupFn = Callable[[], None]


def run_migrations(conn: sqlite3.Connection, migrations: Sequence[Migration], user_version: int,
                   backup: Optional[BackupFn]) -> int:
    """Apply pending migrations. Returns the new user_version.

    If the database already has data (user_version > 0), ``backup`` must succeed
    before anything is migrated."""
    pending = [m for m in migrations if m.version > user_version]
    if not pending:
        return user_version
    if user_version > 0:
        if backup is None:
            raise MigrationError("a backup is required before migrating")
        backup()
    for m in pending:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in m.statements:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                         "VALUES (?, ?, ?, ?)", (m.version, m.name, m.checksum,
                                                 int(time.time() * 1000)))
            conn.execute(f"PRAGMA user_version = {int(m.version)}")
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise MigrationError("foreign key check failed")
            conn.execute("COMMIT")
        except BaseException as e:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            log.error("migration %d (%s) failed: %s", m.version, m.name, type(e).__name__)
            raise MigrationError(f"migration {m.version} ({m.name}) failed") from e
        user_version = m.version
        log.info("applied migration %d (%s)", m.version, m.name)
    return user_version
