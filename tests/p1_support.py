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
