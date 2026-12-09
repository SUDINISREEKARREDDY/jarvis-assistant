"""Helpers for the streaming tests (Run 4, M2). Not collected (name doesn't start with test_).

Ollama's streaming ``/api/chat`` answers with NDJSON lines: ``{"message": {"content": "..."}, "done": false}``
… then ``{"done": true, "done_reason": "stop", "prompt_eval_count": …, "eval_count": …}``.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional, Tuple

import httpx


def line(obj: Dict[str, Any]) -> bytes:
    return (json.dumps(obj) + "\n").encode()


def delta_line(text: str) -> bytes:
    return line({"model": "x", "message": {"role": "assistant", "content": text}, "done": False})


def done_line(reason: str = "stop", prompt: Optional[int] = 11, completion: Optional[int] = 7) -> bytes:
    body: Dict[str, Any] = {"model": "x", "message": {"role": "assistant", "content": ""}, "done": True,
                            "done_reason": reason}
    if prompt is not None:
        body["prompt_eval_count"] = prompt
    if completion is not None:
        body["eval_count"] = completion
    return line(body)


def ndjson(*chunks: str, reason: str = "stop", done: bool = True) -> bytes:
    return b"".join(delta_line(c) for c in chunks) + (done_line(reason) if done else b"")


def stream_reply(*chunks: str, reason: str = "stop", done: bool = True):
    """FakeOllama behaviour: a complete streamed reply (checks that the request asked for stream:true)."""
    def behaviour(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, content=ndjson(*chunks, reason=reason, done=done))
    return behaviour


def raw_stream(body: bytes, status: int = 200):
    def behaviour(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=body)
    return behaviour


class StreamGate:
    """FakeOllama behaviour: streams ``first`` deltas, waits for ``release``, then streams ``rest`` and done.
    ``closed`` becomes True when the response body is closed (finished or aborted by the client)."""

    def __init__(self, first=("Hello",), rest=(" world.",), error_after_first: bool = False) -> None:
        self.first, self.rest = list(first), list(rest)
        self.mid = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False
        self.finished = False
        self.calls = 0
        self.error_after_first = error_after_first

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        assert json.loads(request.content)["stream"] is True

        async def body():
            try:
                for c in self.first:
                    yield delta_line(c)
                self.mid.set()
                await self.release.wait()
                if self.error_after_first:
                    yield line({"error": "model runner crashed /Users/secret"})
                    return
                for c in self.rest:
                    yield delta_line(c)
                yield done_line()
                self.finished = True
            finally:
                self.closed = True

        return httpx.Response(200, content=body())


def parse_sse(text: str) -> List[Tuple[str, Dict[str, Any]]]:
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        ev, data = None, None
        for ln in block.split("\n"):
            if ln.startswith("event: "):
                ev = ln[len("event: "):]
            elif ln.startswith("data: "):
                data = json.loads(ln[len("data: "):])
        assert ev is not None and data is not None, block
        events.append((ev, data))
    return events


async def stream_turn(client, sid: str, message: str = "hello", **extra):
    r = await client.post("/chat/stream", json={"message": message, "session_id": sid, **extra})
    return r, (parse_sse(r.text) if r.headers.get("content-type", "").startswith("text/event-stream") else None)


async def wait_idle(client, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if client.app.state.runner.active == 0:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("turn never finished")
