"""S14: P1 end-to-end against the real local Ollama (design §13.2 ``test_integration_p1``,
adapted to opt-in sessions). Skipped if Ollama is not running or qwen3:4b is not installed.

Each test runs the app in-process (no port is opened) with a database in ``tmp_path``
(never the real ``data/``), sends one request at a time, and keeps generation short:
``num_predict`` is lowered for these tests only, by patching the constant the Ollama
payload reads at call time (``backend.context.RESPONSE_RESERVE``; prompt planning was
computed at import and is unchanged). The fallback model is off so a primary failure
is never hidden.

Run only these with:  .venv/bin/python -m pytest -m integration tests/test_integration_p1.py
"""
from __future__ import annotations

import random
from contextlib import asynccontextmanager

import httpx
import pytest

import backend.context as context
from backend.config import Settings
from backend.main import create_app
from backend.secret_scanner import redact
from backend.storage.repositories import SavedTurn, save_session
from p1_support import db_digest, db_path_in, decide, end, hexid, new_session, say

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

MODEL = "qwen3:4b"
SHORT_REPLY_TOKENS = 128            # num_predict for these tests (the product sends 1024)


def _ollama_ready() -> bool:
    try:
        r = httpx.get("http://127.0.0.1:11434/api/tags", timeout=2, trust_env=False)
        return r.status_code == 200 and any(m.get("name") == MODEL for m in r.json().get("models", []))
    except (httpx.HTTPError, ValueError):
        return False


pytestmark.append(pytest.mark.skipif(not _ollama_ready(),
                                     reason=f"Ollama is not running on 127.0.0.1:11434 or {MODEL} is missing"))


@pytest.fixture(autouse=True)
def short_replies(monkeypatch):
    monkeypatch.setattr(context, "RESPONSE_RESERVE", SHORT_REPLY_TOKENS)


@pytest.fixture
def live(tmp_path):
    """``async with live(**overrides) as client`` — the real app, real Ollama, temp database."""
    @asynccontextmanager
    async def _make(**overrides):
        cfg = Settings(primary_model=MODEL, fallback_model=None, request_timeout=120,
                       db_path=db_path_in(tmp_path), **overrides)
        app = create_app(cfg)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://127.0.0.1:8001", timeout=150) as client:
                client.app = app  # type: ignore[attr-defined]
                yield client
    return _make


async def _messages(client, cid):
    r = await client.get(f"/conversations/{cid}/messages", params={"limit": 100})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def _digits(n: int, seed: int) -> str:
    """Legitimate but token-dense text: qwen3 tokenises each digit separately, while JARVIS's
    planning estimate counts about 3 ASCII characters per token."""
    rng = random.Random(seed)
    return "".join(rng.choice("0123456789") for _ in range(n))


# ------------------------------------------------------------------ recall and isolation
async def test_recall_within_session_and_not_in_another(live):
    async with live() as client:
        a = await new_session(client)
        first = await say(client, a, "Remember this for this chat: my cat is called Zorblat. "
                                     "Reply with just: OK.")
        assert first["context"]["history_messages"] == 0, first
        reply = await say(client, a, "What is my cat called? Answer with just the name.")
        # Every assertion carries the whole reply: live output varies between runs. finish_reason
        # is not asserted here (a verbose answer may hit num_predict); it has its own test.
        assert "zorblat" in reply["response"].lower(), reply
        assert reply["context"]["history_messages"] == 2 and reply["turn"] == 2, reply
        assert reply["model"] == MODEL, reply

        b = await new_session(client)
        other = await say(client, b, "What is my cat called? If you don't know, say: unknown.")
        assert "zorblat" not in other["response"].lower(), other
        assert other["context"]["history_messages"] == 0, other


# ------------------------------------------------------------------ save yes / no
async def test_save_yes_then_resume_recalls_from_saved_history(live):
    async with live() as client:
        sid = await new_session(client)
        await say(client, sid, "Remember this: my boat is named Quillfeather. Reply with just: OK.")
        await end(client, sid)
        saved = (await decide(client, sid, True)).json()
        assert saved["saved"] is True and saved["message_count"] == 2
        cid = saved["conversation_id"]

        resumed = await new_session(client, cid)
        reply = await say(client, resumed, "What is my boat named? Answer with just the name.")
        assert "quillfeather" in reply["response"].lower(), reply["response"]
        assert reply["context"]["history_messages"] == 2        # the saved turn was in the prompt
        await end(client, resumed)
        assert (await decide(client, resumed, False)).json() == {"saved": False, "discarded": True}
        assert len(await _messages(client, cid)) == 2           # "no" added nothing


async def test_save_no_leaves_database_unchanged(live):
    async with live() as client:
        before = await db_digest(client)
        sid = await new_session(client)
        await say(client, sid, "Say hello in three words.")
        await end(client, sid)
        assert (await decide(client, sid, False)).json() == {"saved": False, "discarded": True}
        assert await db_digest(client) == before
        assert (await client.get("/conversations")).json()["items"] == []


# ------------------------------------------------------------------ context overflow
async def test_real_overflow_from_saved_history_is_detected_and_recovered(live):
    async with live() as client:
        cid = hexid(1)
        at = 1_764_000_000_000
        turns = []
        for i in range(6):
            user, rules = redact(f"Reference block {i}: {_digits(1200, seed=i)}")
            assert rules == []                                  # legitimate input, nothing redacted
            turns.append(SavedTurn(user, redact("Noted.")[0], False, False, MODEL, "stop", None, None,
                                   at + 2 * i, at + 2 * i + 1))
        await client.app.state.db.run(save_session, cid, None, False, "reference blocks", turns, at)

        sid = await new_session(client, cid)
        reply = await say(client, sid, "Reply with just the word: OK.")
        ctx = reply["context"]
        # The estimate let every saved turn in; the real count overflowed num_ctx, Ollama
        # refused (truncate:false), and the single retry sent fewer turns.
        assert ctx["retried"] is True, reply
        assert 0 <= ctx["history_messages"] < 12 and ctx["history_messages_omitted"] > 0, reply
        # Small models often ignore "just OK"; with the test's short num_predict a verbose
        # answer ends with "length". Either is a successful, reported turn.
        assert reply["finish_reason"] in ("stop", "length") and reply["response"].strip(), reply


async def test_current_message_alone_too_large_gives_422(live):
    # Raised for this test only, so the message passes validation and reaches Ollama.
    async with live(max_message_chars=32000, max_body_bytes=12 * 32000 + 1024) as client:
        sid = await new_session(client)
        r = await client.post("/chat", json={"message": "Digits: " + _digits(6000, seed=99),
                                             "session_id": sid})
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "context_overflow"
        state = (await client.get(f"/sessions/{sid}")).json()
        assert state["turns"] == 0                              # a failed turn is not kept


# ------------------------------------------------------------------ finish_reason
async def test_finish_reason_length_is_reported_and_saved(live, monkeypatch):
    monkeypatch.setattr(context, "RESPONSE_RESERVE", 16)
    async with live() as client:
        sid = await new_session(client)
        reply = await say(client, sid, "Count from 1 to 200, separated by commas.")
        assert reply["finish_reason"] == "length", reply
        await end(client, sid)
        cid = (await decide(client, sid, True)).json()["conversation_id"]
        assistant = [m for m in await _messages(client, cid) if m["role"] == "assistant"]
        assert [m["finish_reason"] for m in assistant] == ["length"]
        assert assistant[0]["model"] == MODEL


# ------------------------------------------------------------------ memories
async def test_memory_from_api_is_in_the_prompt_but_never_a_message(live):
    memory = "The user's dog is called Pimentoberry."
    async with live() as client:
        r = await client.post("/memories", json={"content": memory})
        assert r.status_code == 201, r.text
        sid = await new_session(client)
        reply = await say(client, sid, "What is my dog called? Answer with just the name.")
        assert "pimentoberry" in reply["response"].lower(), reply["response"]
        assert reply["context"]["memories"] == 1
        await end(client, sid)
        cid = (await decide(client, sid, True)).json()["conversation_id"]
        msgs = await _messages(client, cid)
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert all(memory not in m["content"] for m in msgs)
        assert len((await client.get("/memories")).json()["items"]) == 1   # chat created none


# ------------------------------------------------------------------ redaction
async def test_secret_is_redacted_in_the_saved_copy_but_the_live_reply_is_real(live):
    token = "gh" + "p_" + "Q7rT2mXk9LwZ4bVn8HcJ5yPd3sFa6GeU1oKi"    # built so this file holds no token
    async with live() as client:
        sid = await new_session(client)
        reply = await say(client, sid, f"Repeat this text back exactly, with no other words: {token}")
        assert reply["redacted"] is True
        assert token in reply["response"], reply["response"]  # the model's real answer, once
        await end(client, sid)
        cid = (await decide(client, sid, True)).json()["conversation_id"]
        msgs = await _messages(client, cid)
        assert all(token not in m["content"] for m in msgs)
        assert all("[REDACTED:github_token]" in m["content"] and m["redacted"] for m in msgs)
