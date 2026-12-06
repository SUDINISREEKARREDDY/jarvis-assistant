"""S10: persistence with opt-in storage (design §13.2 row adapted to save_session).

A chat turn stores nothing; only a "yes" decision writes, in one transaction, the
conversation (new or resumed) and every turn. Failures store nothing.
"""
from __future__ import annotations

import httpx
import pytest

import backend.chat_service as chat_service
from backend.chat_service import title_from
from backend.secret_scanner import ScanInputTooLarge
from p1_support import (chat_response, db_path_in, db_rows, decide, end, new_session, overflow_response,
                        saved_conversation, say, scripted)

pytestmark = pytest.mark.anyio
EMPTY = {"conversations": [], "messages": [], "memories": []}


async def test_yes_creates_conversation_with_title_and_messages(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = scripted(
        chat_response("first answer", prompt_eval_count=40, eval_count=3),
        chat_response("second answer", done_reason="length", prompt_eval_count=55, eval_count=1024))
    sid = await new_session(client)
    await say(client, sid, "Plan   a\ttrip\nto Japan")
    await say(client, sid, "in March")
    assert await db_rows(client) == EMPTY                      # a 200 from /chat saved nothing
    await end(client, sid)
    body = (await decide(client, sid, True)).json()
    rows = await db_rows(client)
    (conv,) = rows["conversations"]
    assert conv[0] == body["conversation_id"] and conv[1] == "Plan a trip to Japan"
    msgs = rows["messages"]
    assert [(m[2], m[3]) for m in msgs] == [("user", "Plan   a\ttrip\nto Japan"),
                                           ("assistant", "first answer"),
                                           ("user", "in March"), ("assistant", "second answer")]
    # model, finish_reason, prompt/completion tokens on assistant rows only
    assert [m[5:9] for m in msgs] == [(None, None, None, None), ("qwen3:4b", "stop", 40, 3),
                                      (None, None, None, None), ("qwen3:4b", "length", 55, 1024)]
    assert all(m[9] == 0 for m in msgs)
    created = [m[4] for m in msgs]
    assert created == sorted(created)
    assert conv[2] <= created[0] and conv[3] >= created[-1]


@pytest.mark.parametrize("text,title", [
    ("short", "short"),
    ("x" * 60, "x" * 60),
    ("x" * 61, "x" * 60 + "…"),
    ("word " * 30, ("word " * 12).strip() + "…"),
    ("  lots \n\n of   space\t", "lots of space"),
])
def test_title_from(text, title):
    assert title_from(text) == title


async def test_long_first_message_title(client):
    cid = await saved_conversation(client, "a" * 300, "second")
    rows = await db_rows(client)
    assert rows["conversations"][0] == (cid, "a" * 60 + "…", *rows["conversations"][0][2:])


async def test_no_decision_no_rows(client):
    sid = await new_session(client)
    await say(client, sid)
    await end(client, sid)
    assert await db_rows(client) == EMPTY


async def test_resume_sends_saved_history_and_appends(client, fake_ollama):
    cid = await saved_conversation(client, "my code word is heron")
    sid = await new_session(client, cid)
    reply = await say(client, sid, "what was it?")
    sent = fake_ollama.calls[-1]["messages"]
    assert [m["content"] for m in sent[1:]] == ["my code word is heron", "Hello from qwen", "what was it?"]
    assert reply["context"] == {"history_messages": 2, "history_messages_omitted": 0, "memories": 0,
                                "retried": False}
    await end(client, sid)
    assert (await decide(client, sid, True)).json()["message_count"] == 4
    assert len((await db_rows(client))["messages"]) == 4


async def test_history_survives_restart(make_client, fake_ollama, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        cid = await saved_conversation(c, "remember: heron")
    async with make_client(db_path=path) as c:
        sid = await new_session(c, cid)
        await say(c, sid, "what did I say?")
        assert fake_ollama.calls[-1]["messages"][1]["content"] == "remember: heron"


@pytest.mark.parametrize("failure", ["ollama_502", "ollama_503", "ollama_504", "overflow", "scanner",
                                     "storage"])
async def test_failed_turns_store_nothing_and_are_not_kept(make_client, fake_ollama, monkeypatch, failure):
    async with make_client(raise_app_exceptions=False) as client:
        await _failed_turn(client, fake_ollama, monkeypatch, failure)


async def _failed_turn(client, fake_ollama, monkeypatch, failure):
    sid = await new_session(client)
    await say(client, sid, "kept turn")
    expected = {"ollama_502": 502, "ollama_503": 503, "ollama_504": 504, "overflow": 422,
                "scanner": 500, "storage": 503}[failure]
    if failure == "ollama_502":
        fake_ollama.chat_behaviour = {"qwen3:4b": 500, "llama3.2:3b": 500}
    elif failure == "ollama_503":
        fake_ollama.chat_behaviour["qwen3:4b"] = httpx.ConnectError("refused")
    elif failure == "ollama_504":
        fake_ollama.chat_behaviour["qwen3:4b"] = httpx.ReadTimeout("slow")
    elif failure == "overflow":
        fake_ollama.chat_behaviour["qwen3:4b"] = scripted(overflow_response(9000), overflow_response(9000))
    elif failure == "scanner":
        def boom(text):
            raise ScanInputTooLarge()
        monkeypatch.setattr(chat_service, "redact", boom)
    elif failure == "storage":
        import sqlite3

        def broken(conn):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(chat_service, "load_memories", broken)
    r = await client.post("/chat", json={"message": "this one fails", "session_id": sid})
    assert r.status_code == expected, r.text
    monkeypatch.undo()
    view = (await client.get(f"/sessions/{sid}")).json()
    assert view["turns"] == 1 and view["state"] == "active"
    assert "this one fails" not in str(view["messages"])
    assert await db_rows(client) == EMPTY
    assert client.app.state.session_locks.held(sid) is None
    assert client.app.state.chat_slots._value == client.app.state.settings.max_concurrent_chats


async def test_failed_first_turn_then_save_has_only_good_turns(client, fake_ollama):
    sid = await new_session(client)
    fake_ollama.chat_behaviour["qwen3:4b"] = scripted(httpx.Response(500, json={"error": "x"}))
    fake_ollama.chat_behaviour["llama3.2:3b"] = scripted(httpx.Response(500, json={"error": "x"}),
                                                         chat_response("ok"))
    assert (await client.post("/chat", json={"message": "bad", "session_id": sid})).status_code == 502
    fake_ollama.chat_behaviour["qwen3:4b"] = "good answer"
    await say(client, sid, "good")
    await end(client, sid)
    await decide(client, sid, True)
    assert [m[3] for m in (await db_rows(client))["messages"]] == ["good", "good answer"]


async def test_memories_are_read_into_prompts_but_never_written(client, fake_ollama):
    def add(conn):
        conn.execute("INSERT INTO memories (id, content, created_at, updated_at) VALUES "
                     "(?, 'I prefer metric units.', 1, 1)", ("c" * 32,))
    await client.app.state.db.run(add)
    before = (await db_rows(client))["memories"]
    sid = await new_session(client)
    reply = await say(client, sid, "remember that I like tea, save it as a memory")
    assert reply["context"]["memories"] == 1
    assert "I prefer metric units." in fake_ollama.calls[-1]["messages"][0]["content"]
    await end(client, sid)
    await decide(client, sid, True)
    assert (await db_rows(client))["memories"] == before
