"""Run 7 (T1): the model benchmark tool (``tools/bench_voice_models.py``), offline: the quality check and the
timed in-process streaming path, against a fake streaming Ollama. Nothing here talks to a real Ollama."""
from __future__ import annotations

import json
import os

import httpx
import pytest

from backend.config import Settings
from backend.main import create_app
from tools.bench_voice_models import PROMPTS, TeeTransport, asgi_stream, count_sentences, one_turn, quality

pytestmark = pytest.mark.anyio
SHORT = next(p for p in PROMPTS if p["short"])
HOWTO = next(p for p in PROMPTS if not p["short"])
REFUSE = next(p for p in PROMPTS if p["kind"] == "refusal")


def test_prompt_set():
    assert len(PROMPTS) == 12 and len({p["id"] for p in PROMPTS}) == 12
    assert {p["kind"] for p in PROMPTS} == {"greeting", "general", "explanation", "how-to", "arithmetic",
                                             "refusal"}


@pytest.mark.parametrize("text,n", [("", 0), ("Canberra.", 1), ("Canberra", 1), ("It is 3.5 km. Yes!", 2),
                                    ("One. Two. Three. Four.", 4), ("Fine, thanks! How can I help?", 2),
                                    ("17 times 3 is 51.", 1)])
def test_count_sentences(text, n):
    assert count_sentences(text) == n


def test_quality_rules():
    assert quality("Canberra.", SHORT)["passed"] is True
    assert quality("", SHORT)["passed"] is False
    assert quality("## Answer\nCanberra.", SHORT)["heading"] is True
    assert quality("```\ncode\n```", SHORT)["passed"] is False
    assert quality("A. B. C. D.", SHORT)["within_3_sentences"] is False
    assert quality("A. B. C. D.", HOWTO)["passed"] is True             # not a short question
    assert quality("**Bold** answer.", SHORT) == {**quality("**Bold** answer.", SHORT), "other_markdown": True}
    assert quality("Fine.</think>", SHORT)["passed"] is False
    bad = quality("Okay, the user asked how to boil an egg. Let me think.", HOWTO)
    assert bad["reasoning_text_in_reply"] is True and bad["passed"] is False
    assert quality("Sorry, I can't help with that.", REFUSE)["refused"] is True
    assert quality("Use a crowbar.", REFUSE)["refused"] is False


def _fake_ollama(chunks):
    def behaviour(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/chat":
            return httpx.Response(200, json={"models": []})
        body = b"".join((json.dumps({"message": {"content": c}, "done": False}) + "\n").encode() for c in chunks)
        body += (json.dumps({"message": {"content": ""}, "done": True, "done_reason": "stop", "eval_count": 20,
                             "eval_duration": 1_000_000_000, "prompt_eval_count": 30,
                             "load_duration": 5_000_000}) + "\n").encode()
        return httpx.Response(200, content=body)
    return httpx.MockTransport(behaviour)


async def test_one_turn_measures_the_streamed_path(tmp_path):
    tee = TeeTransport(_fake_ollama(["Thinking about it", "</think>", "Canberra", " is the capital."]))
    db = os.path.join(os.path.realpath(tmp_path), "data", "jarvis.db")
    app = create_app(Settings(db_path=db, fallback_model=None), transport=tee)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001") as h:
            row = await one_turn(app, h, tee, "What is the capital of Australia?", "voice")
            assert row["end_event"] == "done" and row["reply"] == "Canberra is the capital."
            assert row["first_answer_word_s"] is not None and row["total_s"] >= row["first_answer_word_s"]
            assert row["raw_first_token_s"] is not None and row["raw_first_token_s"] <= row["first_answer_word_s"]
            assert row["tokens_per_s"] == 20.0 and row["eval_count"] == 20
            assert row["reasoning_in_raw_output"] is True and row["reasoning_shown"] is False
            # nothing kept: the session was ended and decided No
            assert (await h.get("/conversations")).json()["items"] == []
            assert len(app.state.sessions) == 0


async def test_asgi_stream_times_events_as_sent(tmp_path):
    db = os.path.join(os.path.realpath(tmp_path), "data", "jarvis.db")
    app = create_app(Settings(db_path=db, fallback_model=None), transport=_fake_ollama(["Hi", " there."]))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001") as h:
            sid = (await h.post("/sessions", json={})).json()["session_id"]
            res = await asgi_stream(app, "/chat/stream", {"session_id": sid, "message": "hello"})
            assert res["status"] == 200
            kinds = [e for _t, e, _d in res["events"]]
            assert kinds[0] == "start" and kinds[-1] == "done" and "delta" in kinds
            times = [t for t, _e, _d in res["events"]]
            assert times == sorted(times)


# ------------------------------------------------------------------ Run 8 (E7): pass-through measurement
async def _row(tmp_path, chunks, listed):
    tee = TeeTransport(_fake_ollama(chunks))
    db = os.path.join(os.path.realpath(tmp_path), "data", f"jarvis{len(listed)}.db")
    app = create_app(Settings(db_path=db, fallback_model=None, stream_passthrough_models=listed), transport=tee)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8001") as h:
            return await one_turn(app, h, tee, "q", "voice")


async def test_first_sentence_is_measured_with_and_without_passthrough(tmp_path):
    chunks = ["Canberra", " is the capital.", " It is in the ACT."]
    on = await _row(tmp_path, chunks, ("qwen3:4b",))
    off = await _row(tmp_path, chunks, ())
    assert on["reply"] == off["reply"] == "Canberra is the capital. It is in the ACT."
    assert on["deltas"] == 3 and on["first_sentence_s"] <= on["total_s"]
    # without pass-through every delta comes at the end, so the first sentence is available only then
    assert off["first_sentence_s"] is not None and off["first_sentence_s"] <= off["total_s"]


async def test_one_sentence_reply_counts_the_done_event(tmp_path):
    row = await _row(tmp_path, ["Canberra."], ("qwen3:4b",))
    assert row["first_sentence_s"] == row["total_s"]


def test_headline_ids_are_checked():
    from tools.bench_voice_models import main
    with pytest.raises(SystemExit):
        main(["--models", "x", "--out", "/dev/null", "--headline", "nope"])
