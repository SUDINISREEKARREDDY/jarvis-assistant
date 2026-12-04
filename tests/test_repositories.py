"""Repositories (design §6): SQL, transaction types, timestamps, consented saves, memory limits."""
import dataclasses
import sqlite3

import pytest

from backend.config import Settings
from backend.limits import MAX_MEMORIES
from backend.secret_scanner import RedactedText, redact
from backend.storage import repositories as repo
from backend.storage.database import Database
from backend.storage.migrations import MIGRATIONS, run_migrations

CID = "c" * 32


class TracedConnection(sqlite3.Connection):
    trace: list


@pytest.fixture
def c():
    conn = sqlite3.connect(":memory:", isolation_level=None, factory=TracedConnection)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    run_migrations(conn, MIGRATIONS, 0, None)
    trace = []
    conn.set_trace_callback(trace.append)
    conn.trace = trace
    yield conn
    conn.close()


def _turn(u="hello", a="hi there", at=10, **kw):
    return repo.SavedTurn(user=redact(u)[0], assistant=redact(a)[0], user_redacted=False,
                          assistant_redacted=False, model="qwen3:4b", finish_reason="stop",
                          prompt_tokens=3, completion_tokens=4, user_at=at, assistant_at=at + 1, **kw)


def _save(c, cid=CID, turns=None, title="t", resume=False, base=None, now=100):
    return repo.save_session(c, cid, base, resume, title, turns or [_turn()], now)


class raises_rb:
    """pytest.raises that also rolls back, as Database._invoke does in production."""
    def __init__(self, c, exc, match=None):
        self.c, self.cm = c, pytest.raises(exc, match=match)

    def __enter__(self):
        return self.cm.__enter__()

    def __exit__(self, *exc_info):
        if self.c.in_transaction:
            self.c.execute("ROLLBACK")
        return self.cm.__exit__(*exc_info)


def _begins(trace):
    return [s for s in trace if s.startswith("BEGIN")]


def test_transaction_types(c):
    _save(c)
    assert _begins(c.trace) == ["BEGIN IMMEDIATE"]
    c.trace.clear()
    repo.get_conversation(c, CID)
    repo.list_conversations(c, 10, None)
    repo.load_memories(c)
    assert _begins(c.trace) == []
    repo.list_messages(c, CID, 10, None)
    repo.load_resume_context(c, CID)
    repo.list_memories(c, 10, None)
    assert _begins(c.trace) == ["BEGIN DEFERRED"] * 3
    c.trace.clear()
    repo.rename_conversation(c, CID, "x", 200)
    repo.create_memory(c, "a" * 32, "fact", 1)
    repo.update_memory(c, "a" * 32, "fact 2", 2)
    repo.delete_memory(c, "a" * 32)
    repo.delete_conversation(c, CID)
    assert _begins(c.trace) == ["BEGIN IMMEDIATE"] * 5
    assert not c.in_transaction


def test_save_session_new_conversation(c):
    res = _save(c, turns=[_turn(at=10), _turn("second", "reply", at=20)])
    assert res.created and len(res.message_ids) == 4
    conv = repo.get_conversation(c, CID)
    assert (conv.title, conv.created_at, conv.updated_at, conv.message_count) == ("t", 10, 21, 4)
    msgs, more = repo.list_messages(c, CID, 10, None)
    assert [m.role for m in msgs] == ["user", "assistant"] * 2 and not more


def test_save_session_refuses_unredacted_types(c):
    bad = repo.SavedTurn(user="plain str", assistant=RedactedText("x"), user_redacted=False,
                         assistant_redacted=False, model="m", finish_reason="stop", prompt_tokens=None,
                         completion_tokens=None, user_at=1, assistant_at=1)
    with pytest.raises(TypeError):
        _save(c, turns=[bad])
    sneaky = repo.SavedTurn(user=RedactedText("key ghp_" + "a" * 36), assistant=RedactedText("x"),
                            user_redacted=False, assistant_redacted=False, model="m",
                            finish_reason="stop", prompt_tokens=None, completion_tokens=None,
                            user_at=1, assistant_at=1)
    with pytest.raises(ValueError, match="secret"):
        _save(c, turns=[sneaky])
    with pytest.raises(ValueError, match="nothing"):
        repo.save_session(c, CID, None, False, "t", [], 1)
    assert c.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


def test_resume_appends_and_detects_changes(c):
    _save(c)
    ctx = repo.load_resume_context(c, CID)
    res = _save(c, resume=True, base=ctx.last_message_id, turns=[_turn("more", "ok", at=50)])
    assert not res.created and repo.get_conversation(c, CID).message_count == 4
    with raises_rb(c, repo.ConversationChanged):                         # base advanced meanwhile
        _save(c, resume=True, base=ctx.last_message_id)
    with raises_rb(c, repo.ConversationChanged):
        _save(c, cid="d" * 32, resume=True, base=None)                  # base deleted / missing


@pytest.mark.anyio
async def test_save_session_all_or_nothing():
    db = Database(Settings())
    await db.start()
    try:
        too_long = dataclasses.replace(_turn(), model="m" * 200)       # violates CHECK at insert
        with pytest.raises(sqlite3.IntegrityError):
            await db.run(repo.save_session, CID, None, False, "t", [_turn(), too_long], 1)
        counts = await db.run(lambda c: (c.in_transaction,
                                         c.execute("SELECT count(*) FROM conversations").fetchone()[0],
                                         c.execute("SELECT count(*) FROM messages").fetchone()[0]))
        assert counts == (False, 0, 0)
    finally:
        await db.close()


def test_resume_context(c):
    _save(c, turns=[_turn(at=i) for i in range(1, 76)])                 # 150 messages
    ctx = repo.load_resume_context(c, CID)
    assert len(ctx.rows_newest_first) == 100 and not ctx.incomplete
    assert ctx.rows_newest_first[0][0] == "assistant"
    c.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
              "VALUES (?, 'user', 'dangling', 999)", (CID,))
    assert repo.load_resume_context(c, CID).incomplete
    with raises_rb(c, repo.NotFound):
        repo.load_resume_context(c, "e" * 32)


def test_list_conversations_order_and_pages(c):
    for i, cid in enumerate(["1" * 32, "2" * 32, "3" * 32]):
        _save(c, cid=cid, turns=[_turn(at=10)])                          # equal updated_at → id tie-break
    page1, more = repo.list_conversations(c, 2, None)
    assert [r.id for r in page1] == ["3" * 32, "2" * 32] and more
    last = page1[-1]
    page2, more = repo.list_conversations(c, 2, (last.updated_at, last.id))
    assert [r.id for r in page2] == ["1" * 32] and not more


def test_list_messages_before(c):
    _save(c, turns=[_turn(at=i) for i in range(1, 4)])
    page, more = repo.list_messages(c, CID, 2, None)
    assert [m.id for m in page] == [5, 6] and more
    page, more = repo.list_messages(c, CID, 2, 5)
    assert [m.id for m in page] == [3, 4] and more
    page, more = repo.list_messages(c, CID, 10, 1)
    assert page == [] and not more
    with raises_rb(c, repo.NotFound):
        repo.list_messages(c, "e" * 32, 10, None)


def test_rename_timestamps(c):
    _save(c, turns=[_turn(at=100)])
    before = repo.get_conversation(c, CID)
    c.trace.clear()
    same = repo.rename_conversation(c, CID, "t", 500)                   # unchanged → no write
    assert same == before and not any(s.startswith("UPDATE") for s in c.trace)
    older = repo.rename_conversation(c, CID, "new", 5)                  # clock went backwards
    assert older.updated_at == before.updated_at and older.created_at == before.created_at
    newer = repo.rename_conversation(c, CID, "newer", 900)
    assert newer.updated_at == 900 and newer.title == "newer"
    with raises_rb(c, repo.NotFound):
        repo.rename_conversation(c, "e" * 32, "x", 1)


def test_delete_conversation(c):
    _save(c)
    repo.delete_conversation(c, CID)
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    with raises_rb(c, repo.NotFound):
        repo.delete_conversation(c, CID)


def test_memory_timestamps_and_noop(c):
    m = repo.create_memory(c, "a" * 32, "fact", 100)
    assert (m.created_at, m.updated_at) == (100, 100)
    c.trace.clear()
    assert repo.update_memory(c, "a" * 32, "fact", 999) == m
    assert not any(s.startswith("UPDATE") for s in c.trace)
    back = repo.update_memory(c, "a" * 32, "fact v2", 50)                # older clock
    assert (back.created_at, back.updated_at) == (100, 100)
    fwd = repo.update_memory(c, "a" * 32, "fact v3", 300)
    assert (fwd.created_at, fwd.updated_at, fwd.content) == (100, 300, "fact v3")


def test_memory_duplicates_and_limits(c):
    repo.create_memory(c, "a" * 32, "one", 1)
    repo.create_memory(c, "b" * 32, "two", 1)
    with raises_rb(c, repo.Duplicate):
        repo.create_memory(c, "c" * 32, "one", 1)
    with raises_rb(c, repo.Duplicate):
        repo.update_memory(c, "b" * 32, "one", 2)
    for i in range(2, MAX_MEMORIES):
        repo.create_memory(c, f"{i:032x}", f"m{i}", 1)
    with raises_rb(c, repo.LimitReached):
        repo.create_memory(c, "f" * 32, "fifty-first", 1)
    repo.update_memory(c, "a" * 32, "one, edited", 2)                    # editing at the limit is fine


def test_memory_token_limit_excludes_own_content(c):
    big = "x" * 480                                                       # ≈ 161 estimated tokens each
    for i in range(4):
        repo.create_memory(c, f"{i:032x}", big + str(i), 1)
    with raises_rb(c, repo.LimitReached):
        repo.create_memory(c, "f" * 32, big + "new", 1)                   # would exceed 768
    repo.update_memory(c, f"{0:032x}", big + "edited", 2)                 # replaces its own share
    usage = repo.memory_usage(c)
    assert usage["count"] == 4 and usage["max_tokens"] == 768 and usage["estimated_tokens"] <= 768


def test_list_memories_pages(c):
    for i in range(3):
        repo.create_memory(c, f"{i:032x}", f"m{i}", 10)
    page, more, usage = repo.list_memories(c, 2, None)
    assert [m.content for m in page] == ["m0", "m1"] and more and usage["count"] == 3
    page, more, _ = repo.list_memories(c, 2, (page[-1].created_at, page[-1].id))
    assert [m.content for m in page] == ["m2"] and not more
    with pytest.raises(repo.NotFound):
        repo.get_memory(c, "e" * 32)
    with raises_rb(c, repo.NotFound):
        repo.delete_memory(c, "e" * 32)
