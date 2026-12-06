"""S10: redaction per turn, at save, and on every way back into a prompt (design §9.3, §9.4).

The original user message goes to Ollama once (its own turn) and the original reply
is returned once (its HTTP response). Everything kept, in memory or on disk, is
redacted; later prompts only ever see redacted text.
"""
from __future__ import annotations

import pytest

from backend.context import REDACTION_NOTICE
from p1_support import (db_path_in, db_rows, decide, end, new_session, raw_bytes, saved_conversation,
                        say)

pytestmark = pytest.mark.anyio

# Synthetic values in the formats the scanner knows (not real credentials).
GH = "ghp_" + "Zq7Rk2Lm9Xw4Tn8Vb3Hc6Jd1Fg5Sy0Pa2Qe4"
GH_PH = "[REDACTED:github_token]"
SLACK = "xoxb-" + "1234567890-ABCDEFghij"
SLACK_PH = "[REDACTED:slack_token]"


async def test_secret_in_user_message(make_client, fake_ollama, tmp_path):
    path = db_path_in(tmp_path)
    async with make_client(db_path=path) as c:
        sid = await new_session(c)
        reply = await say(c, sid, f"why does {GH} get a 401?")
        assert fake_ollama.calls[-1]["messages"][-1]["content"] == f"why does {GH} get a 401?"  # original
        assert reply["redacted"] is True and reply["response"] == "Hello from qwen"
        view = (await c.get(f"/sessions/{sid}")).json()
        assert view["messages"][0] == {"role": "user", "content": f"why does {GH_PH} get a 401?",
                                       "redacted": True}
        assert GH not in str(view)
        await end(c, sid)
        await decide(c, sid, True)
        rows = await db_rows(c)
        assert rows["conversations"][0][1] == f"why does {GH_PH} get a 401?"      # title redacted
        assert rows["messages"][0][3] == f"why does {GH_PH} get a 401?" and rows["messages"][0][9] == 1
        assert rows["messages"][1][9] == 0
    assert GH.encode() not in raw_bytes(path)


async def test_secret_only_in_reply(make_client, fake_ollama, tmp_path):
    path = db_path_in(tmp_path)
    fake_ollama.chat_behaviour["qwen3:4b"] = f"Use the token {SLACK} in the header."
    async with make_client(db_path=path) as c:
        sid = await new_session(c)
        reply = await say(c, sid, "which token?")
        assert reply["response"] == f"Use the token {SLACK} in the header."     # original, once
        assert reply["redacted"] is True
        view = (await c.get(f"/sessions/{sid}")).json()
        assert view["messages"][1]["content"] == f"Use the token {SLACK_PH} in the header."
        assert view["messages"][1]["redacted"] is True and view["messages"][0]["redacted"] is False
        await end(c, sid)
        await decide(c, sid, True)
        rows = await db_rows(c)
        assert rows["messages"][1][3] == f"Use the token {SLACK_PH} in the header."
        assert rows["messages"][1][9] == 1
    assert SLACK.encode() not in raw_bytes(path)


async def test_next_turn_sees_only_the_placeholder_and_the_notice(client, fake_ollama):
    sid = await new_session(client)
    await say(client, sid, f"my token is {GH}")
    await say(client, sid, "what was it?")
    payload = str(fake_ollama.calls[-1])
    assert GH not in payload
    assert GH_PH in payload
    assert fake_ollama.calls[-1]["messages"][0]["content"].endswith(REDACTION_NOTICE)
    assert REDACTION_NOTICE not in fake_ollama.calls[0]["messages"][0]["content"]


async def test_resumed_saved_history_is_redacted_text(client, fake_ollama):
    cid = await saved_conversation(client, f"keep {GH} safe")
    sid = await new_session(client, cid)
    await say(client, sid, "and now?")
    payload = str(fake_ollama.calls[-1])
    assert GH not in payload and GH_PH in payload


def _insert_raw_turn(conn, cid, user, assistant):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, 't', 1, 1)",
                 (cid,))
    conn.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                 "VALUES (?, 'user', ?, 2)", (cid, user))
    conn.execute("INSERT INTO messages (conversation_id, role, content, created_at, model) "
                 "VALUES (?, 'assistant', ?, 3, 'm')", (cid, assistant))
    conn.execute("COMMIT")


async def test_unredacted_row_written_outside_jarvis_is_redacted_in_the_prompt(client, fake_ollama,
                                                                               jarvis_logs):
    cid = "d" * 32
    await client.app.state.db.run(_insert_raw_turn, cid, f"raw {GH}", "ok")
    sid = await new_session(client, cid)
    await say(client, sid, "continue")
    payload = str(fake_ollama.calls[-1])
    assert GH not in payload and GH_PH in payload
    assert fake_ollama.calls[-1]["messages"][0]["content"].endswith(REDACTION_NOTICE)
    assert "history_rescan_hit" in jarvis_logs.text
    assert GH not in jarvis_logs.text
    rows = await db_rows(client)
    assert rows["messages"][0][3] == f"raw {GH}"                       # the stored row is left as is


async def test_memory_matching_a_rule_is_redacted_in_the_prompt(client, fake_ollama, jarvis_logs):
    def add(conn):
        conn.execute("INSERT INTO memories (id, content, created_at, updated_at) VALUES (?, ?, 1, 1)",
                     ("e" * 32, f"deploy key {GH}"))
    await client.app.state.db.run(add)
    sid = await new_session(client)
    await say(client, sid, "hi")
    system = fake_ollama.calls[-1]["messages"][0]["content"]
    assert GH not in system and f"deploy key {GH_PH}" in system
    assert "memory_rescan_hit" in jarvis_logs.text and GH not in jarvis_logs.text


async def test_p0_style_turn_keeps_nothing_and_logs_no_secret(client, fake_ollama, jarvis_logs):
    r = await client.post("/chat", json={"message": f"token {GH}"})
    assert r.status_code == 200 and set(r.json()) == {"assistant", "response", "model"}
    assert GH not in jarvis_logs.text
    assert len(client.app.state.sessions) == 0


async def test_logs_have_rule_names_not_values(client, jarvis_logs):
    sid = await new_session(client)
    await say(client, sid, f"{GH} and {SLACK}")
    assert "rules=github_token,slack_token" in jarvis_logs.text
    assert GH not in jarvis_logs.text and SLACK not in jarvis_logs.text
