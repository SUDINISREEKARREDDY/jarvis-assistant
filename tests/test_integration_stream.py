"""Run 4 M2: streaming against the real local Ollama (qwen3:4b). Skipped if Ollama is not running.

* ``test_live_stream_ttft`` measures time to first token (TTFT, first text delta) and generation speed
  (Ollama's ``eval_count`` / generation wall time) at the service level, because the in-process ASGI
  transport buffers HTTP bodies and would hide the first-token time.
* ``test_live_chat_stream_endpoint`` runs one streamed session turn through the real app (temp database,
  no port opened) and checks the event order and the transcript.
* ``test_live_cancel`` cancels a long streamed answer and checks nothing was kept.

Measurements are printed and, if ``JARVIS_LIVE_METRICS_FILE`` is set, appended there as JSON lines.
Run only these with:  .venv/bin/python -m pytest -m integration tests/test_integration_stream.py -s
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager

import httpx
import pytest

import backend.context as context
from backend.config import Settings
from backend.context import plan_first
from backend.main import create_app
from backend.ollama_service import ChatResult, OllamaService
from p1_support import db_path_in, new_session
from stream_support import parse_sse

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

MODEL = "qwen3:4b"
SHORT_REPLY_TOKENS = 128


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


def _record(name: str, data: dict) -> None:
    line = json.dumps({"test": name, **data})
    print("\nLIVE-METRIC " + line)
    path = os.environ.get("JARVIS_LIVE_METRICS_FILE")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


@asynccontextmanager
async def _live_app(tmp_path):
    cfg = Settings(primary_model=MODEL, fallback_model=None, request_timeout=120, db_path=db_path_in(tmp_path))
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001",
                                     timeout=150) as client:
            client.app = app  # type: ignore[attr-defined]
            yield client


async def test_live_stream_ttft():
    svc = OllamaService(Settings(primary_model=MODEL, fallback_model=None, request_timeout=120))
    try:
        # warm-up (model load), not measured
        async for _ in svc.chat_stream(plan_first([], [], "Say OK.")):
            pass
        runs = []
        for prompt in ("In two sentences, why is the sky blue?", "Name three primary colours, one per line.",
                       "In two sentences, what does a CPU do?"):
            t0 = time.perf_counter()
            first = None
            deltas = 0
            result = None
            async for item in svc.chat_stream(plan_first([], [], prompt)):
                if isinstance(item, ChatResult):
                    result = item
                else:
                    deltas += 1
                    if first is None:
                        first = time.perf_counter() - t0
            total = time.perf_counter() - t0
            assert result is not None and result.text and first is not None
            gen = total - first
            tps = (result.completion_tokens or 0) / gen if gen > 0 else 0.0
            runs.append({"ttft_s": round(first, 3), "total_s": round(total, 3), "deltas": deltas,
                         "completion_tokens": result.completion_tokens, "tokens_per_s": round(tps, 1)})
        ttfts = sorted(r["ttft_s"] for r in runs)
        _record("live_stream_ttft", {"model": MODEL, "runs": runs, "ttft_median_s": ttfts[len(ttfts) // 2]})
        assert all(r["deltas"] >= 2 for r in runs)                 # really streamed, not one block
    finally:
        await svc.aclose()


async def test_live_chat_stream_endpoint(tmp_path):
    async with _live_app(tmp_path) as client:
        sid = await new_session(client)
        r = await client.post("/chat/stream", json={"message": "Reply with one short sentence about tea.",
                                                    "session_id": sid})
        assert r.status_code == 200
        events = parse_sse(r.text)
        kinds = [e for e, _ in events]
        assert kinds[0] == "start" and kinds[-1] == "done" and kinds.count("delta") >= 2
        done = events[-1][1]
        assert done["model"] == MODEL and "".join(d["text"] for e, d in events if e == "delta") == done["response"]
        v = (await client.get(f"/sessions/{sid}")).json()
        assert v["turns"] == 1 and v["messages"][1]["content"] == done["response"]


async def test_live_cancel(tmp_path):
    async with _live_app(tmp_path) as client:
        sid = await new_session(client)
        task = asyncio.create_task(client.post(
            "/chat/stream", json={"message": "Count slowly from 1 to 200, one number per line.", "session_id": sid}))
        for _ in range(600):                                        # wait until the turn is generating
            if client.app.state.session_locks.held(sid) == "turn":
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(1.5)
        t0 = time.perf_counter()
        c = await client.post(f"/sessions/{sid}/cancel")
        cancel_s = time.perf_counter() - t0
        assert c.status_code == 200
        events = parse_sse((await task).text)
        kinds = [e for e, _ in events]
        if c.json()["cancelled"]:
            assert kinds[-1] == "cancelled"
            assert (await client.get(f"/sessions/{sid}")).json()["turns"] == 0
        else:                                                       # finished before the cancel arrived
            assert kinds[-1] == "done"
        assert client.app.state.session_locks.held(sid) is None
        _record("live_cancel", {"cancelled": c.json()["cancelled"], "cancel_response_s": round(cancel_s, 3)})
