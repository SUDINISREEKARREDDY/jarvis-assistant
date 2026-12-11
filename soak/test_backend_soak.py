"""300 streamed turns through the whole backend with a fake Ollama, random cancels, fallbacks, broken streams and client
disconnects; then the long seeded fuzz runs. Seeds are fixed."""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import random
import threading
import time

import httpx
import pytest

from backend.config import Settings
from backend.main import create_app
from backend.ollama_service import strip_reasoning
from fuzz_backend import fuzz_calculator, fuzz_router, fuzz_schema, fuzz_think_filter, quiet
from p1_support import db_path_in, db_rows, decide, end, new_session
from stream_support import delta_line, done_line, line, parse_sse

pytestmark = [pytest.mark.slow, pytest.mark.anyio]
PRIMARY, FALLBACK = "qwen3:4b-instruct-2507-q4_K_M", "llama3.2:3b"
TURNS = 300


class FakeModel:
    """Streams a random reply; sometimes fails before the first word, sometimes in the middle."""

    def __init__(self, r: random.Random) -> None:
        self.r = r
        self.open = 0                          # response bodies not yet closed
        self.calls = {PRIMARY: 0, FALLBACK: 0}
        self.replies = {}                      # user text -> the last full text each model wrote

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": PRIMARY}, {"name": FALLBACK}]})
        payload = json.loads(request.content)
        model, r = payload["model"], self.r
        self.calls[model] += 1
        kind = r.random()
        if kind < (0.15 if model == PRIMARY else 0.03):
            return httpx.Response(r.choice([404, 500]), json={"error": "model problem /Users/secret"})
        words = [r.choice(["Hello ", "world. ", "\n", "İ ", " ", "<think>hidden</think> ", "a < b ", "\U0001f600 "])
                 for _ in range(r.randint(1, 25))] + ["end."]
        broken = r.random() < 0.06
        self.replies[payload["messages"][-1]["content"]] = "".join(words)

        return httpx.Response(200, stream=Body(self, words, broken))


class Body(httpx.AsyncByteStream):
    """Counts as open until the backend closes the response, as a real connection would. (A plain generator body is
    not closed by httpx when the response is, so it would show leaks that are not there.)"""

    def __init__(self, model: FakeModel, words, broken) -> None:
        self.model, self.words, self.broken, self.closed = model, words, broken, False
        model.open += 1

    async def __aiter__(self):
        r = self.model.r
        for i, w in enumerate(self.words):
            yield delta_line(w)
            if r.random() < 0.3:
                await asyncio.sleep(r.random() * 0.003)
            if self.broken and i == len(self.words) // 2:
                yield r.choice([b"not json\n", line({"error": "runner crashed"})])
                return
        yield done_line()

    async def aclose(self) -> None:
        if not self.closed:
            self.closed = True
            self.model.open -= 1


def fds() -> int:
    return len(os.listdir("/dev/fd"))


async def settled(app) -> None:
    for _ in range(1000):
        if app.state.runner.active == 0:
            await asyncio.sleep(0.05)                           # let finished tasks' callbacks run before counting
            return
        await asyncio.sleep(0.005)
    raise AssertionError("turns still running")


async def drive(app, c, model, r, turns, expected, seen) -> None:
    away = set()

    async def one(sid: str, n: int) -> None:
        text = f"question {sid[:6]} {turns}-{n}"
        task = asyncio.ensure_future(c.post("/chat/stream", json={"message": text, "session_id": sid}))
        how = r.random()
        if how < 0.25:
            await asyncio.sleep(r.random() * 0.02)
            x = await c.post(f"/sessions/{sid}/cancel")
            assert x.status_code == 200, x.text
        elif how < 0.32:
            await asyncio.sleep(r.random() * 0.01)
            task.cancel()                                       # the page went away: the turn itself goes on
            await asyncio.gather(task, return_exceptions=True)
            seen["disconnect"] += 1
            away.add(sid)
            return
        resp = await task
        if resp.status_code in (409, 429):                      # its own unfinished turn (the page went away), or no slot
            assert resp.status_code == 429 or sid in away, resp.text
            seen["busy"] += 1
            return
        away.discard(sid)
        events = parse_sse(resp.text)
        last, data = events[-1]
        seen[last] += 1
        names = [e for e, _ in events[:-1]]
        # cancelled while the memories were still being read: no "start" yet
        assert names == ["start"] + ["delta"] * (len(names) - 1) or (names == [] and last == "cancelled"), names
        assert "hidden" not in resp.text and "/Users/secret" not in resp.text
        if last == "done":
            live = "".join(d["text"] for e, d in events if e == "delta")
            assert data["response"] == strip_reasoning(model.replies[text]) == live
            seen["fallback"] += data["model"] == FALLBACK
            expected[sid].append((text, data["response"]))

    sids = list(expected)
    for n in range(0, turns, 3):
        await asyncio.gather(*(one(s, n + i) for i, s in enumerate(r.sample(sids, 3))))
        if r.random() < 0.1:
            await settled(app)
    await settled(app)


@pytest.mark.parametrize("seed", [831, 832])
async def test_300_streamed_turns_leak_nothing(tmp_path, seed):
    logging.disable(logging.CRITICAL)
    try:
        r = random.Random(seed)
        model = FakeModel(r)
        s = Settings(db_path=db_path_in(tmp_path), primary_model=PRIMARY, fallback_model=FALLBACK, max_concurrent_chats=3,
                     stream_passthrough_models=(PRIMARY, FALLBACK))
        tasks0, threads0, fds0 = len(asyncio.all_tasks()), threading.active_count(), fds()
        app = create_app(s, transport=httpx.MockTransport(model))
        seen = dict.fromkeys(("done", "cancelled", "error", "busy", "disconnect", "fallback"), 0)
        started = time.perf_counter()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001") as c:
                c.app = app
                expected = {await new_session(c): [] for _ in range(6)}
                await drive(app, c, model, r, 30, expected, seen)        # warm up, then compare
                gc.collect()
                tasks1, threads1, fds1 = len(asyncio.all_tasks()), threading.active_count(), fds()
                await drive(app, c, model, r, TURNS, expected, seen)
                gc.collect()
                tasks2, threads2, fds2 = len(asyncio.all_tasks()), threading.active_count(), fds()
                assert (tasks2, threads2, fds2) == (tasks1, threads1, fds1)
                assert model.open == 0 and app.state.chat_slots._value == 3 and not app.state.stream_turns
                assert len(app.state.session_locks) == 0
                # transcripts: every finished turn, in order; cancelled and failed ones never. A turn whose page went away
                # may be there too (it finishes on its own), with the model's own answer.
                saved = {}
                for i, (sid, want) in enumerate(expected.items()):
                    msgs = (await c.get(f"/sessions/{sid}")).json()["messages"]
                    pairs = [(a["content"], b["content"]) for a, b in zip(msgs[::2], msgs[1::2])]
                    assert [p for p in pairs if p in want] == want and len(set(pairs)) == len(pairs)
                    for p in set(pairs) - set(want):
                        assert p[1] == strip_reasoning(model.replies[p[0]]), p
                    await end(c, sid)
                    if i % 2 == 0:
                        saved[(await decide(c, sid, True)).json()["conversation_id"]] = pairs
                    else:
                        assert (await decide(c, sid, False)).json()["discarded"] is True
                rows = await db_rows(c)
                for cid, pairs in saved.items():
                    got = [m[3] for m in rows["messages"] if m[1] == cid]
                    assert got == [x for p in pairs for x in p]
                assert len(rows["conversations"]) == 3 and rows["memories"] == []
        await asyncio.sleep(0.05)
        gc.collect()
        after = (len(asyncio.all_tasks()), threading.active_count(), fds())
        print(f"\nSOAK backend seed={seed}: {time.perf_counter() - started:.1f} s {json.dumps(seen)} calls={model.calls} "
              f"tasks/threads/fds before={(tasks0, threads0, fds0)} warm={(tasks1, threads1, fds1)} "
              f"after {TURNS} turns={(tasks2, threads2, fds2)} closed={after}")
        assert after[0] == tasks0 and after[2] <= fds0 + 1 and after[1] <= threads0 + 1
        assert min(seen[k] for k in ("done", "cancelled", "error", "disconnect", "fallback")) > 5, seen
    finally:
        logging.disable(logging.NOTSET)


@pytest.mark.parametrize("name,fn,seed", [("think filter", fuzz_think_filter, 9101), ("router", fuzz_router, 9102),
                                          ("schema", fuzz_schema, 9103), ("calculator", fuzz_calculator, 9104)])
def test_long_fuzz(name, fn, seed):
    t = time.perf_counter()
    seen = quiet(fn, seed, 40_000)
    print(f"\nSOAK fuzz {name} seed={seed} cases=40000: {time.perf_counter() - t:.1f} s {json.dumps(seen)}")
