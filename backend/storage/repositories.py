"""All SQL (design §6). Synchronous; run only on the database worker via Database.run/submit.

Transaction boundaries:
* writes:  BEGIN IMMEDIATE … COMMIT (ROLLBACK on any error, by Database._invoke)
* multi-statement reads: BEGIN DEFERRED … COMMIT (one consistent snapshot)
* single-statement reads: no explicit transaction
Values are always bound parameters. Nothing here runs after a COMMIT except
returning: cleanup (e.g. WAL checkpoints) is a separate job.

Conversations and messages are written only by ``save_session``, which runs
only after the user explicitly agreed to save (opt-in storage), and accepts
only ``RedactedText``.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from backend.context import HISTORY_FETCH_MAX, memory_tokens
from backend.limits import MAX_MEMORIES, MAX_MEMORY_TOKENS
from backend.secret_scanner import RedactedText, scan
from backend.storage.migrations import MIGRATIONS


class NotFound(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind                       # "conversation" | "memory"


class Duplicate(Exception):
    pass


class LimitReached(Exception):
    pass


class ConversationChanged(Exception):
    """The saved conversation a session resumed was changed or deleted meanwhile."""


class RepairRefused(Exception):
    def __init__(self, reason: str, details: Optional[list] = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details or []


@dataclass(frozen=True)
class ConversationRow:
    id: str
    title: str
    created_at: int
    updated_at: int
    message_count: int


@dataclass(frozen=True)
class MessageRow:
    id: int
    role: str
    content: str
    created_at: int
    model: Optional[str]
    finish_reason: Optional[str]
    redacted: bool


@dataclass(frozen=True)
class MemoryRow:
    id: str
    content: str
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class ResumeContext:
    conversation: ConversationRow
    last_message_id: Optional[int]
    rows_newest_first: Tuple[Tuple[str, str, int], ...]     # (role, content, redacted)
    incomplete: bool


@dataclass(frozen=True)
class SavedTurn:
    user: RedactedText
    assistant: RedactedText
    user_redacted: bool
    assistant_redacted: bool
    model: str
    finish_reason: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    user_at: int
    assistant_at: int


@dataclass(frozen=True)
class SaveResult:
    conversation_id: str
    message_ids: Tuple[int, ...]
    created: bool


# ------------------------------------------------------------------ conversations
_CONV_SELECT = ("SELECT c.id, c.title, c.created_at, c.updated_at, "
                "(SELECT count(*) FROM messages m WHERE m.conversation_id = c.id) "
                "FROM conversations c")


def get_conversation(c: sqlite3.Connection, cid: str) -> ConversationRow:
    row = c.execute(_CONV_SELECT + " WHERE c.id = ?", (cid,)).fetchone()
    if row is None:
        raise NotFound("conversation")
    return ConversationRow(*row)


def list_conversations(c: sqlite3.Connection, limit: int,
                       after: Optional[Tuple[int, str]]) -> Tuple[List[ConversationRow], bool]:
    if after is None:
        rows = c.execute(_CONV_SELECT + " ORDER BY c.updated_at DESC, c.id DESC LIMIT ?",
                         (limit + 1,)).fetchall()
    else:
        rows = c.execute(_CONV_SELECT + " WHERE (c.updated_at, c.id) < (?, ?) "
                         "ORDER BY c.updated_at DESC, c.id DESC LIMIT ?",
                         (after[0], after[1], limit + 1)).fetchall()
    return [ConversationRow(*r) for r in rows[:limit]], len(rows) > limit


def rename_conversation(c: sqlite3.Connection, cid: str, title: str, now: int) -> ConversationRow:
    c.execute("BEGIN IMMEDIATE")
    row = c.execute("SELECT title FROM conversations WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise NotFound("conversation")
    if row[0] != title:
        c.execute("UPDATE conversations SET title = ?, updated_at = max(?, updated_at) WHERE id = ?",
                  (title, now, cid))
    out = get_conversation(c, cid)
    c.execute("COMMIT")
    return out


def delete_conversation(c: sqlite3.Connection, cid: str) -> None:
    c.execute("BEGIN IMMEDIATE")
    cur = c.execute("DELETE FROM conversations WHERE id = ?", (cid,))
    if cur.rowcount == 0:
        raise NotFound("conversation")
    if c.execute("SELECT count(*) FROM messages WHERE conversation_id = ?", (cid,)).fetchone()[0]:
        raise sqlite3.DatabaseError("messages remained after delete")
    c.execute("COMMIT")


def checkpoint_truncate(c: sqlite3.Connection) -> Tuple[int, int, int]:
    return tuple(c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())


# ------------------------------------------------------------------ messages
def list_messages(c: sqlite3.Connection, cid: str, limit: int,
                  before: Optional[int]) -> Tuple[List[MessageRow], bool]:
    c.execute("BEGIN DEFERRED")
    if c.execute("SELECT 1 FROM conversations WHERE id = ?", (cid,)).fetchone() is None:
        raise NotFound("conversation")
    sql = ("SELECT id, role, content, created_at, model, finish_reason, redacted FROM messages "
           "WHERE conversation_id = ?")
    args: list = [cid]
    if before is not None:
        sql += " AND id < ?"
        args.append(before)
    rows = c.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    c.execute("COMMIT")
    page = [MessageRow(r[0], r[1], r[2], r[3], r[4], r[5], bool(r[6])) for r in rows[:limit]]
    page.reverse()
    return page, len(rows) > limit


def load_resume_context(c: sqlite3.Connection, cid: str) -> ResumeContext:
    c.execute("BEGIN DEFERRED")
    conv = get_conversation(c, cid)
    rows = c.execute("SELECT id, role, content, redacted FROM messages WHERE conversation_id = ? "
                     "ORDER BY id DESC LIMIT ?", (cid, HISTORY_FETCH_MAX)).fetchall()
    c.execute("COMMIT")
    last_id = rows[0][0] if rows else None
    incomplete = bool(rows) and rows[0][1] == "user"
    return ResumeContext(conv, last_id, tuple((r[1], r[2], r[3]) for r in rows), incomplete)


def load_memories(c: sqlite3.Connection) -> List[str]:
    return [r[0] for r in c.execute("SELECT content FROM memories ORDER BY created_at, id")]


def save_session(c: sqlite3.Connection, conversation_id: str, base_last_id: Optional[int],
                 resume: bool, title: Optional[str], turns: Sequence[SavedTurn],
                 now: int) -> SaveResult:
    """Persist a consented session in ONE transaction. Only redacted text is accepted."""
    if not turns:
        raise ValueError("nothing to save")
    for t in turns:
        if not isinstance(t.user, RedactedText) or not isinstance(t.assistant, RedactedText):
            raise TypeError("only redacted text can be saved")
        if scan(t.user) or scan(t.assistant):
            raise ValueError("text still contains a detected secret")
    c.execute("BEGIN IMMEDIATE")
    if resume:
        if c.execute("SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)).fetchone() is None:
            raise ConversationChanged()
        last = c.execute("SELECT max(id) FROM messages WHERE conversation_id = ?",
                         (conversation_id,)).fetchone()[0]
        if last != base_last_id:
            raise ConversationChanged()
    else:
        first_at = min(turns[0].user_at, now)
        c.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                  (conversation_id, title, first_at, first_at))
    ids: List[int] = []
    for t in turns:
        ids.append(c.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at, redacted) "
            "VALUES (?, 'user', ?, ?, ?)",
            (conversation_id, str(t.user), t.user_at, int(t.user_redacted))).lastrowid)
        ids.append(c.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at, model, finish_reason, "
            "prompt_tokens, completion_tokens, redacted) VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, str(t.assistant), max(t.assistant_at, t.user_at), t.model,
             t.finish_reason, t.prompt_tokens, t.completion_tokens,
             int(t.assistant_redacted))).lastrowid)
    c.execute("COMMIT")
    return SaveResult(conversation_id, tuple(ids), not resume)


# ------------------------------------------------------------------ memories
def _check_memory_write(c: sqlite3.Connection, content: str, exclude_id: Optional[str]) -> None:
    others = c.execute("SELECT id, content FROM memories WHERE id IS NOT ?", (exclude_id,)).fetchall()
    if any(o[1] == content for o in others):
        raise Duplicate()
    if exclude_id is None and len(others) >= MAX_MEMORIES:
        raise LimitReached()
    if memory_tokens([o[1] for o in others] + [content]) > MAX_MEMORY_TOKENS:
        raise LimitReached()


def create_memory(c: sqlite3.Connection, mid: str, content: str, now: int) -> MemoryRow:
    c.execute("BEGIN IMMEDIATE")
    _check_memory_write(c, content, None)
    c.execute("INSERT INTO memories (id, content, created_at, updated_at) VALUES (?, ?, ?, ?)",
              (mid, content, now, now))
    c.execute("COMMIT")
    return MemoryRow(mid, content, now, now)


def get_memory(c: sqlite3.Connection, mid: str) -> MemoryRow:
    row = c.execute("SELECT id, content, created_at, updated_at FROM memories WHERE id = ?",
                    (mid,)).fetchone()
    if row is None:
        raise NotFound("memory")
    return MemoryRow(*row)


def update_memory(c: sqlite3.Connection, mid: str, content: str, now: int) -> MemoryRow:
    c.execute("BEGIN IMMEDIATE")
    row = c.execute("SELECT content FROM memories WHERE id = ?", (mid,)).fetchone()
    if row is None:
        raise NotFound("memory")
    if row[0] != content:
        _check_memory_write(c, content, mid)
        c.execute("UPDATE memories SET content = ?, updated_at = max(?, updated_at) WHERE id = ?",
                  (content, now, mid))
    out = get_memory(c, mid)
    c.execute("COMMIT")
    return out


def delete_memory(c: sqlite3.Connection, mid: str) -> None:
    c.execute("BEGIN IMMEDIATE")
    if c.execute("DELETE FROM memories WHERE id = ?", (mid,)).rowcount == 0:
        raise NotFound("memory")
    c.execute("COMMIT")


def memory_usage(c: sqlite3.Connection) -> Dict[str, int]:
    contents = load_memories(c)
    return {"count": len(contents), "max_count": MAX_MEMORIES,
            "estimated_tokens": memory_tokens(contents), "max_tokens": MAX_MEMORY_TOKENS}


def list_memories(c: sqlite3.Connection, limit: int,
                  after: Optional[Tuple[int, str]]) -> Tuple[List[MemoryRow], bool, Dict[str, int]]:
    c.execute("BEGIN DEFERRED")
    if after is None:
        rows = c.execute("SELECT id, content, created_at, updated_at FROM memories "
                         "ORDER BY created_at, id LIMIT ?", (limit + 1,)).fetchall()
    else:
        rows = c.execute("SELECT id, content, created_at, updated_at FROM memories "
                         "WHERE (created_at, id) > (?, ?) ORDER BY created_at, id LIMIT ?",
                         (after[0], after[1], limit + 1)).fetchall()
    usage = memory_usage(c)
    c.execute("COMMIT")
    return [MemoryRow(*r) for r in rows[:limit]], len(rows) > limit, usage


# ------------------------------------------------------------------ repair (design §4.8)
_DIGEST_COLS = ("id, conversation_id, role, content, created_at, model, finish_reason, "
                "prompt_tokens, completion_tokens, redacted")

_VIOLATIONS_SQL = """
WITH seq AS (
  SELECT id, conversation_id, role,
         LAG(role) OVER (PARTITION BY conversation_id ORDER BY id) AS prev
  FROM messages)
SELECT conversation_id, id, role, prev FROM seq
WHERE (prev IS NULL AND role <> 'user') OR prev = role
ORDER BY conversation_id, id"""

_TARGETS_SQL = """
SELECT m.id, m.conversation_id FROM messages m
WHERE m.role = 'user'
  AND m.id = (SELECT max(x.id) FROM messages x WHERE x.conversation_id = m.conversation_id)
ORDER BY m.id"""


def messages_digest(c: sqlite3.Connection, exclude_ids: Sequence[int] = ()) -> str:
    excluded = set(exclude_ids)
    h = hashlib.sha256()
    for row in c.execute(f"SELECT {_DIGEST_COLS} FROM messages ORDER BY id"):
        if row[0] in excluded:
            continue
        h.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def alternation_violations(c: sqlite3.Connection) -> List[Tuple[str, str]]:
    out = []
    for cid, _id, role, prev in c.execute(_VIOLATIONS_SQL):
        kind = ("starts_with_assistant" if prev is None else
                "consecutive_user" if role == "user" else "consecutive_assistant")
        out.append((cid, kind))
    return out


def list_incomplete(c: sqlite3.Connection) -> List[Tuple[str, int]]:
    return [(cid, c.execute("SELECT count(*) FROM messages WHERE conversation_id = ?",
                            (cid,)).fetchone()[0])
            for _id, cid in c.execute(_TARGETS_SQL).fetchall()]


def expected_trigger_sql(version: int) -> Dict[str, str]:
    out = {}
    for m in MIGRATIONS[:version]:
        for s in m.statements:
            if s.startswith("CREATE TRIGGER "):
                out[s.split()[2]] = s
    return out


def repair_incomplete(c: sqlite3.Connection, backup_digest: str, user_version: int,
                      before_begin_hook=None) -> int:
    """R1–R6: remove only each conversation's final unanswered user message, atomically."""
    if before_begin_hook is not None:
        before_begin_hook(c)
    c.execute("BEGIN IMMEDIATE")
    triggers = {n: s for n, s in c.execute(
        "SELECT name, sql FROM sqlite_schema WHERE type = 'trigger' ORDER BY name")}
    if triggers != expected_trigger_sql(user_version):                              # R1
        raise RepairRefused("unexpected database triggers")
    if messages_digest(c) != backup_digest:                                         # R2
        raise RepairRefused("database changed since backup; run the command again")
    violations = alternation_violations(c)                                          # R3
    if violations:
        raise RepairRefused("irregular conversations need manual review", violations)
    targets = c.execute(_TARGETS_SQL).fetchall()                                    # R4
    if len({cid for _id, cid in targets}) != len(targets):
        raise RepairRefused("duplicate targets")
    total_before = c.execute("SELECT count(*) FROM messages").fetchone()[0]
    ids = [t[0] for t in targets]
    digest_keep = messages_digest(c, exclude_ids=ids)
    for mid, cid in targets:                                                        # R5
        cur = c.execute("DELETE FROM messages WHERE id = ? AND conversation_id = ? AND role = 'user' "
                        "AND id = (SELECT max(x.id) FROM messages x WHERE x.conversation_id = ?)",
                        (mid, cid, cid))
        if cur.rowcount != 1:
            raise RepairRefused("a target changed during repair")
    # R6
    if ids and c.execute(f"SELECT count(*) FROM messages WHERE id IN ({','.join('?' * len(ids))})",
                         ids).fetchone()[0]:
        raise RepairRefused("post-check failed: target still present")
    if c.execute("SELECT count(*) FROM messages").fetchone()[0] != total_before - len(ids):
        raise RepairRefused("post-check failed: message count")
    if messages_digest(c) != digest_keep:
        raise RepairRefused("post-check failed: other messages changed")
    if c.execute(_TARGETS_SQL).fetchone() is not None or alternation_violations(c):
        raise RepairRefused("post-check failed: conversations still irregular")
    if c.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RepairRefused("post-check failed: foreign keys")
    c.execute("COMMIT")
    return len(ids)
