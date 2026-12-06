"""S12: nothing a user typed or received reaches the logs (design §13.2 test_p1_logging_privacy).

Markers in messages, replies, titles, memories, secrets, Origin values and session IDs are
checked against everything captured under the ``jarvis`` logger at DEBUG. Rule names and counts
must appear. No SQLite error text reaches a response or a log.
"""
from __future__ import annotations

import sqlite3

import httpx
import pytest

import backend.chat_service as chat_service
from p1_support import db_path_in, decide, end, new_session

pytestmark = pytest.mark.anyio
GH = "ghp_" + "Zq7Rk2Lm9Xw4Tn8Vb3Hc6Jd1Fg5Sy0Pa2Qe4"
SLACK = "xoxb-" + "1234567890-ABCDEFghij"
M = {k: f"{k}-marker-a71f" for k in ("msg", "reply", "title", "memory", "memory2", "origin", "p0",
                                      "sqlite", "ollama", "resume")}


async def test_full_flow_leaves_no_user_data_in_logs(make_client, fake_ollama, tmp_path, jarvis_logs):
    fake_ollama.chat_behaviour["qwen3:4b"] = f"{M['reply']} here is {SLACK}"
    sids = []
    async with make_client(db_path=db_path_in(tmp_path)) as c:
        mem = (await c.post("/memories", json={"content": M["memory"]})).json()
        await c.patch(f"/memories/{mem['id']}", json={"content": M["memory2"]})
        assert (await c.post("/memories", json={"content": f"key {GH}"})).status_code == 422
        sid = await new_session(c)
        sids.append(sid)
        r = await c.post("/chat", json={"message": f"{M['msg']} {GH}", "session_id": sid})
        assert r.status_code == 200 and r.json()["redacted"] is True
        await c.get(f"/sessions/{sid}")
        await end(c, sid)
        cid = (await decide(c, sid, True)).json()["conversation_id"]
        await c.patch(f"/conversations/{cid}", json={"title": M["title"]})
        assert (await c.patch(f"/conversations/{cid}", json={"title": f"t {GH}"})).status_code == 422
        await c.get("/conversations")
        await c.get(f"/conversations/{cid}/messages")
        sid = await new_session(c, cid)
        sids.append(sid)
        await c.post("/chat", json={"message": M["resume"], "session_id": sid})
        await end(c, sid)
        await decide(c, sid, False)
        assert (await c.post("/sessions", json={}, headers={"Origin": f"http://{M['origin']}"})).status_code == 403
        await c.post("/chat", json={"message": M["p0"]})
        sids.append(await new_session(c))                     # discarded at shutdown
        await c.delete(f"/conversations/{cid}")
        await c.delete(f"/memories/{mem['id']}")
    text = jarvis_logs.text
    for value in [*M.values(), GH, SLACK, *sids]:
        assert value not in text, value
    assert "rules=github_token,slack_token" in text            # rule names do appear
    assert "redactions=2" in text                              # and counts
    assert "rule=github_token" in text                         # refused memory/title: rule only
    assert "reason=foreign" in text
    assert "chat ok model=qwen3:4b" in text


async def test_sqlite_error_text_never_reaches_responses_or_logs(client, monkeypatch, jarvis_logs):
    def broken(conn):
        raise sqlite3.OperationalError(f"near \"{M['sqlite']}\": syntax error")
    monkeypatch.setattr(chat_service, "load_memories", broken)
    r = await client.post("/chat", json={"message": "x"})
    assert r.status_code == 503
    assert M["sqlite"] not in r.text and "syntax" not in r.text
    assert M["sqlite"] not in jarvis_logs.text and "syntax error" not in jarvis_logs.text
    assert "type=OperationalError" in jarvis_logs.text


async def test_ollama_error_bodies_are_not_logged(client, fake_ollama, jarvis_logs):
    def bad(request):
        return httpx.Response(500, json={"error": M["ollama"]})
    fake_ollama.chat_behaviour = {"qwen3:4b": bad, "llama3.2:3b": bad}
    sid = await new_session(client)
    r = await client.post("/chat", json={"message": M["msg"], "session_id": sid})
    assert r.status_code == 502
    for v in (M["ollama"], M["msg"], sid):
        assert v not in jarvis_logs.text and (v == sid or v not in r.text)


async def test_ids_in_paths_are_masked(client, jarvis_logs):
    cid = "c" * 32
    await client.get(f"/conversations/{cid}")
    await client.get(f"/memories/{'d' * 32}")
    assert cid not in jarvis_logs.text and "d" * 32 not in jarvis_logs.text
    assert "GET /conversations/:id -> 404" in jarvis_logs.text
