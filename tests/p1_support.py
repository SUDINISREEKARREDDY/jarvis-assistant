"""Helpers for P1 tests (not collected as tests: the name doesn't start with test_).

P0's conftest.py is intentionally untouched; P1 tests use its fixtures
(``fake_ollama``, ``make_client``, ``jarvis_logs``) plus these helpers.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterator


def real_dir(tmp_path: Path) -> Path:
    """tmp_path with symlinks resolved (/var -> /private/var on macOS)."""
    return Path(os.path.realpath(tmp_path))


def db_path_in(tmp_path: Path, sub: str = "data") -> str:
    return str(real_dir(tmp_path) / sub / "jarvis.db")


@contextlib.contextmanager
def umask(value: int) -> Iterator[None]:
    old = os.umask(value)
    try:
        yield
    finally:
        os.umask(old)


def mode(path: Path) -> int:
    return os.lstat(path).st_mode & 0o7777


def other_process_can_lock(lock_path: str) -> bool:
    """Try an exclusive non-blocking flock from a separate process (no script file)."""
    code = ("import fcntl,os,sys\n"
            "fd=os.open(sys.argv[1], os.O_RDWR)\n"
            "try:\n    fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept BlockingIOError:\n    sys.exit(3)\n"
            "sys.exit(0)\n")
    done = subprocess.run([sys.executable, "-I", "-c", code, lock_path], timeout=15)
    assert done.returncode in (0, 3), done.returncode
    return done.returncode == 0


# ------------------------------------------------------------------ Ollama fixtures (S9)
# Exact context-overflow bodies recorded live at S8 (V2, Ollama 0.34.2, truncate:false,
# "word " x 6000, num_ctx 4096). VERIFIED against live Ollama on 2026-12-06; see
# ../deliverables/S8_ollama_results.md. HTTP status 400.
V2_OVERFLOW_STATUS = 400
V2_OVERFLOW_BODY_QWEN = (
    '{"error":"{\\"error\\":{\\"code\\":400,\\"message\\":\\"request (6011 tokens) exceeds the '
    'available context size (4096 tokens), try increasing it\\",\\"type\\":\\"exceed_context_size_error'
    '\\",\\"n_prompt_tokens\\":6011,\\"n_ctx\\":4096}}"}')
V2_OVERFLOW_BODY_LLAMA = (
    '{"error":"{\\"error\\":{\\"code\\":400,\\"message\\":\\"request (6026 tokens) exceeds the '
    'available context size (4096 tokens), try increasing it\\",\\"type\\":\\"exceed_context_size_error'
    '\\",\\"n_prompt_tokens\\":6026,\\"n_ctx\\":4096}}"}')
# V3 (truncate key omitted): also 400, different text, no counts. Not an overflow JARVIS
# can receive (it always sends truncate:false); used to prove it is NOT classified.
V3_BODY = ('{"error":"the prompt is longer than the context length currently available to the model; '
           'shorten the prompt, adjust the context length in settings, or use a model with a longer '
           'context length"}')


def overflow_body_text(n_prompt_tokens: int = 6011, n_ctx: int = 4096) -> str:
    """The V2 body with other counts, built the way Ollama builds it (compact JSON in a string)."""
    import json
    inner = {"error": {"code": 400,
                       "message": f"request ({n_prompt_tokens} tokens) exceeds the available context "
                                  f"size ({n_ctx} tokens), try increasing it",
                       "type": "exceed_context_size_error",
                       "n_prompt_tokens": n_prompt_tokens, "n_ctx": n_ctx}}
    return json.dumps({"error": json.dumps(inner, separators=(",", ":"))}, separators=(",", ":"))


def overflow_response(n_prompt_tokens: int = 6011, n_ctx: int = 4096):
    import httpx
    return httpx.Response(V2_OVERFLOW_STATUS, content=overflow_body_text(n_prompt_tokens, n_ctx).encode(),
                          headers={"content-type": "application/json; charset=utf-8"})


def chat_response(content: str, done_reason: str = "stop", prompt_eval_count=None, eval_count=None):
    """A successful /api/chat reply shaped like Ollama's (stream:false)."""
    import httpx
    body = {"model": "x", "message": {"role": "assistant", "content": content}, "done": True,
            "done_reason": done_reason}
    if prompt_eval_count is not None:
        body["prompt_eval_count"] = prompt_eval_count
    if eval_count is not None:
        body["eval_count"] = eval_count
    return httpx.Response(200, json=body)


def scripted(*responses):
    """A FakeOllama callable behaviour that returns the given responses in order."""
    queue = list(responses)

    def behaviour(request):
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
    behaviour.remaining = queue            # type: ignore[attr-defined]
    return behaviour


# ------------------------------------------------------------------ sessions and storage (S10+)
SAVE_QUESTION = "Would you like to save this conversation?"


class FakeClock:
    """Injectable unix-ms clock: ``client.app.state.clock = FakeClock()``."""

    def __init__(self, start_ms: int = 1_764_000_000_000) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += int(seconds * 1000)


async def new_session(client, conversation_id=None):
    body = {} if conversation_id is None else {"conversation_id": conversation_id}
    r = await client.post("/sessions", json=body)
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


async def say(client, sid, message="hello"):
    r = await client.post("/chat", json={"message": message, "session_id": sid})
    assert r.status_code == 200, r.text
    return r.json()


async def end(client, sid):
    r = await client.post(f"/sessions/{sid}/end")
    assert r.status_code == 200, r.text
    return r.json()


async def decide(client, sid, save):
    return await client.post(f"/sessions/{sid}/decision", json={"save": save})


async def saved_conversation(client, *messages):
    """Run a session with these user messages and save it. Returns the conversation id."""
    sid = await new_session(client)
    for m in messages or ("hello",):
        await say(client, sid, m)
    await end(client, sid)
    r = await decide(client, sid, True)
    assert r.status_code == 200 and r.json()["saved"] is True, r.text
    return r.json()["conversation_id"]


def _rows(c):
    return {
        "conversations": c.execute("SELECT id, title, created_at, updated_at FROM conversations "
                                   "ORDER BY id").fetchall(),
        "messages": c.execute("SELECT id, conversation_id, role, content, created_at, model, "
                              "finish_reason, prompt_tokens, completion_tokens, redacted FROM messages "
                              "ORDER BY id").fetchall(),
        "memories": c.execute("SELECT id, content, created_at, updated_at FROM memories "
                              "ORDER BY id").fetchall(),
    }


async def db_rows(client):
    """Every user-data row, read through the app's own database worker."""
    return await client.app.state.db.run(_rows)


async def db_digest(client) -> str:
    import hashlib
    import json
    rows = await db_rows(client)
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def file_rows(path: str):
    """Rows of a closed database file, opened read-only (never by the app)."""
    import sqlite3
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return _rows(c)
    finally:
        c.close()


def raw_bytes(path: str) -> bytes:
    """The database file plus its -wal and -journal (whatever exists), as raw bytes."""
    out = b""
    for suffix in ("", "-wal", "-journal"):
        p = path + suffix
        if os.path.exists(p):
            with open(p, "rb") as f:
                out += f.read()
    return out


class Gate:
    """A FakeOllama behaviour that blocks until released (asyncio.Event)."""

    def __init__(self, reply: str = "slow reply") -> None:
        import asyncio
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.reply = reply
        self.calls = 0

    async def __call__(self, request):
        import httpx
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        if isinstance(self.reply, BaseException):
            raise self.reply
        if isinstance(self.reply, int):
            return httpx.Response(self.reply, json={"error": "boom"})
        return httpx.Response(200, json={"message": {"role": "assistant", "content": self.reply}})


# ------------------------------------------------------------------ storage API (S11)
def _turns(n, at, prefix="q"):
    from backend.secret_scanner import redact
    from backend.storage.repositories import SavedTurn
    return [SavedTurn(redact(f"{prefix}{i}")[0], redact(f"a{i}")[0], False, False, "qwen3:4b", "stop",
                      None, None, at + 2 * i, at + 2 * i + 1) for i in range(n)]


async def insert_conversation(client, cid, title="t", turns=1, at=1_764_000_000_000, prefix="q"):
    """Store a conversation directly (as a consented save would) with known timestamps."""
    from backend.storage.repositories import save_session
    return await client.app.state.db.run(save_session, cid, None, False, title, _turns(turns, at, prefix),
                                         at)


def hexid(n: int) -> str:
    return f"{n:032x}"
