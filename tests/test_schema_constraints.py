"""Schema 0001: every CHECK, FK, cascade and trigger; limits match backend.limits."""
import re
import sqlite3
from pathlib import Path

import pytest

from backend import limits
from backend.storage.migrations import MIGRATIONS, run_migrations

CID = "a" * 32
README = Path(__file__).resolve().parent.parent / "README.md"


@pytest.fixture
def c():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    run_migrations(conn, MIGRATIONS, 0, None)
    yield conn
    conn.close()


def _conv(c, cid=CID, title="t", t=1):
    c.execute("INSERT INTO conversations VALUES (?, ?, ?, ?)", (cid, title, t, t))


def _msg(c, role, content="x", cid=CID, model=None, t=1, **extra):
    if role == "assistant" and model is None:
        model = "qwen3:4b"
    cols = ["conversation_id", "role", "content", "created_at", "model"] + list(extra)
    c.execute(f"INSERT INTO messages ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
              (cid, role, content, t, model, *extra.values()))


def _rejects(fn, match=None):
    with pytest.raises(sqlite3.IntegrityError, match=match):
        fn()


@pytest.mark.parametrize("cid", ["A" * 32, "a" * 31, "g" * 32, "a" * 33])
def test_conversation_id_format(c, cid):
    _rejects(lambda: _conv(c, cid=cid))


@pytest.mark.parametrize("title", ["", "   ", "a\nb", "a\rb", "x" * (limits.TITLE_MAX_CHARS + 1)])
def test_title_rules(c, title):
    _rejects(lambda: _conv(c, title=title))


def test_title_at_limit_ok(c):
    _conv(c, title="x" * limits.TITLE_MAX_CHARS)


def test_updated_before_created_rejected(c):
    _rejects(lambda: c.execute("INSERT INTO conversations VALUES (?, 't', 5, 4)", (CID,)))


def test_message_rules(c):
    _conv(c)
    _rejects(lambda: _msg(c, "system"))
    _rejects(lambda: _msg(c, "user", content=""))
    _rejects(lambda: _msg(c, "user", content="x" * (limits.CONTENT_MAX_CHARS + 1)))
    _rejects(lambda: _msg(c, "user", model="qwen3:4b"))                       # user with a model
    _rejects(lambda: _msg(c, "user", finish_reason="stop"))
    _rejects(lambda: _msg(c, "user", redacted=2))
    _msg(c, "user", content="x" * limits.CONTENT_MAX_CHARS)
    _rejects(lambda: c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                               "VALUES (?, 'assistant', 'a', 1)", (CID,)))     # assistant w/o model
    _rejects(lambda: _msg(c, "assistant", finish_reason="maybe"))
    _msg(c, "assistant", finish_reason="length", prompt_tokens=5, completion_tokens=7)


def test_unknown_conversation_rejected_by_fk(c):
    _rejects(lambda: _msg(c, "user", cid="b" * 32), "FOREIGN KEY")


@pytest.mark.parametrize("roles", [["assistant"], ["user", "user"], ["user", "assistant", "assistant"]])
def test_alternation_enforced(c, roles):
    _conv(c)
    for r in roles[:-1]:
        _msg(c, r)
    _rejects(lambda: _msg(c, roles[-1]), "alternate")


def test_alternation_is_per_conversation(c):
    _conv(c)
    _conv(c, cid="b" * 32)
    _msg(c, "user")
    _msg(c, "user", cid="b" * 32)
    _msg(c, "assistant")
    _msg(c, "assistant", cid="b" * 32)


def test_touch_trigger_never_decreases(c):
    _conv(c, t=10)
    _msg(c, "user", t=50)
    assert c.execute("SELECT updated_at FROM conversations").fetchone()[0] == 50
    _msg(c, "assistant", t=20)                                                   # older clock
    assert c.execute("SELECT updated_at FROM conversations").fetchone()[0] == 50


def test_messages_append_only_but_deletable(c):
    _conv(c)
    _msg(c, "user")
    _rejects(lambda: c.execute("UPDATE messages SET content = 'changed'"), "append-only")
    c.execute("DELETE FROM messages")


def test_immutable_keys(c):
    _conv(c)
    c.execute("UPDATE conversations SET title = 'new', updated_at = 2")
    _rejects(lambda: c.execute("UPDATE conversations SET id = ?", ("b" * 32,)), "immutable")
    _rejects(lambda: c.execute("UPDATE conversations SET created_at = 0 + 2"), "immutable")
    c.execute("INSERT INTO memories VALUES (?, 'm', 1, 1)", (CID,))
    c.execute("UPDATE memories SET content = 'n', updated_at = 2")
    _rejects(lambda: c.execute("UPDATE memories SET created_at = 2"), "immutable")


def test_cascade_delete(c):
    _conv(c)
    _msg(c, "user")
    _msg(c, "assistant")
    c.execute("DELETE FROM conversations")
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


@pytest.mark.parametrize("content", ["", "  ", "a\nb", "a\rb", "x" * (limits.MEMORY_MAX_CHARS + 1)])
def test_memory_rules(c, content):
    _rejects(lambda: c.execute("INSERT INTO memories VALUES (?, ?, 1, 1)", (CID, content)))


def test_memory_unique_and_count_limit(c):
    c.execute("INSERT INTO memories VALUES (?, 'same', 1, 1)", ("0" * 32,))
    _rejects(lambda: c.execute("INSERT INTO memories VALUES (?, 'same', 1, 1)", ("1" * 32,)), "UNIQUE")
    for i in range(1, limits.MAX_MEMORIES):
        c.execute("INSERT INTO memories VALUES (?, ?, 1, 1)", (f"{i:032x}", f"m{i}"))
    _rejects(lambda: c.execute("INSERT INTO memories VALUES (?, 'one too many', 1, 1)", ("f" * 32,)),
             "memory count limit")


def test_limits_match_constants(c):
    sql = {n: s for n, s in c.execute("SELECT name, sql FROM sqlite_schema")}
    assert f"BETWEEN 1 AND {limits.TITLE_MAX_CHARS}" in sql["conversations"]
    assert f"BETWEEN 1 AND {limits.CONTENT_MAX_CHARS}" in sql["messages"]
    assert f"BETWEEN 1 AND {limits.MEMORY_MAX_CHARS}" in sql["memories"]
    assert f">= {limits.MAX_MEMORIES}" in sql["memories_max_count"]
    assert limits.MAX_SCAN_CHARS == limits.CONTENT_MAX_CHARS
    nums = {int(n) for n in re.findall(r"BETWEEN 1 AND (\d+)", sql["conversations"] + sql["memories"])}
    assert nums == {limits.TITLE_MAX_CHARS, limits.MEMORY_MAX_CHARS}
