"""S11: memories are separate from conversations and are never written from chat."""
from __future__ import annotations

import pytest

from p1_support import FakeClock, Gate, db_rows, decide, end, new_session, saved_conversation, say

pytestmark = pytest.mark.anyio


async def test_chat_never_writes_memories(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = "Sure, I'll remember that you like tea."
    sid = await new_session(client)
    await say(client, sid, "Remember that I like tea. Save it as a memory.")
    await end(client, sid)
    await decide(client, sid, True)
    assert (await db_rows(client))["memories"] == []
    assert (await client.get("/memories")).json()["items"] == []


async def test_memories_go_to_prompts_in_creation_order(client, fake_ollama):
    # Order is (created_at, id); memories made within one millisecond tie and are ordered by
    # their random id (design §7.12), so the clock moves between creations here.
    clock = FakeClock()
    client.app.state.clock = clock
    for text in ("first fact", "second fact", "third fact"):
        assert (await client.post("/memories", json={"content": text})).status_code == 201
        clock.advance(0.001)
    sid = await new_session(client)
    reply = await say(client, sid, "hi")
    system = fake_ollama.calls[-1]["messages"][0]["content"]
    assert system.index("first fact") < system.index("second fact") < system.index("third fact")
    assert reply["context"]["memories"] == 3
    r = await client.post("/chat", json={"message": "p0 style"})        # P0 turns use them too
    assert "first fact" in fake_ollama.calls[-1]["messages"][0]["content"] and r.status_code == 200


async def test_memories_never_appear_in_saved_conversations(client):
    await client.post("/memories", json={"content": "memory-only text 4c1f"})
    cid = await saved_conversation(client, "hello")
    items = (await client.get(f"/conversations/{cid}/messages")).json()["items"]
    assert "memory-only text 4c1f" not in str(items)


async def test_reply_in_progress_keeps_the_memories_it_started_with(client, fake_ollama):
    gate = Gate("ok")
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    await client.post("/memories", json={"content": "old memory"})
    sid = await new_session(client)
    import asyncio
    turn = asyncio.create_task(client.post("/chat", json={"message": "x", "session_id": sid}))
    await gate.entered.wait()
    r = await client.post("/memories", json={"content": "new memory"})       # does not wait
    assert r.status_code == 201
    gate.release.set()
    assert (await turn).json()["context"]["memories"] == 1
    assert "new memory" not in fake_ollama.calls[0]["messages"][0]["content"]
    fake_ollama.chat_behaviour["qwen3:4b"] = "next"
    assert (await say(client, sid, "y"))["context"]["memories"] == 2


async def test_deleting_conversations_keeps_memories_and_vice_versa(client):
    m = (await client.post("/memories", json={"content": "stays"})).json()
    cid = await saved_conversation(client, "hello")
    assert (await client.delete(f"/conversations/{cid}")).status_code == 204
    assert (await client.get(f"/memories/{m['id']}")).status_code == 200
    cid = await saved_conversation(client, "hello again")
    assert (await client.delete(f"/memories/{m['id']}")).status_code == 204
    assert (await client.get(f"/conversations/{cid}")).status_code == 200
