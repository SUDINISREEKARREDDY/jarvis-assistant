"""Run 4 M2 (E1): OllamaService.chat_stream — payload, deltas, reasoning, fallback and overflow rules."""
from __future__ import annotations

import json

import httpx
import pytest

from backend.config import Settings
from backend.context import StoredTurn, plan_first
from backend.ollama_service import (ChatResult, ContextOverflow, ModelNotFound, OllamaBadResponse, OllamaError,
                                    OllamaService, OllamaTimeout, OllamaUnavailable, _ThinkFilter)
from p1_support import overflow_response, scripted
from stream_support import delta_line, done_line, line, ndjson, raw_stream, stream_reply

pytestmark = pytest.mark.anyio


class Fake:
    def __init__(self, behaviours):
        self.behaviours = behaviours            # model -> behaviour(request) or list of them
        self.calls = []

    def __call__(self, request):
        payload = json.loads(request.content)
        self.calls.append(payload)
        b = self.behaviours[payload["model"]]
        if isinstance(b, list):
            b = b.pop(0)
        if isinstance(b, BaseException):
            raise b
        return b(request)

    @property
    def models(self):
        return [c["model"] for c in self.calls]


def svc(fake, **kw):
    return OllamaService(Settings(**kw), transport=httpx.MockTransport(fake))


def history(n):
    return [StoredTurn(f"user {i} " + "x" * 400, f"assistant {i} " + "y" * 400, False) for i in range(n)]


async def collect(service, plan):
    deltas, results = [], []
    async for item in service.chat_stream(plan):
        (results if isinstance(item, ChatResult) else deltas).append(item)
    return deltas, results


async def test_payload_is_the_non_streaming_payload_with_stream_true():
    plan = plan_first([], history(2), "what is 2+2?")
    seen = {}

    def nonstream(request):
        seen["plain"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "4"}, "done": True})

    s1 = svc(Fake({"qwen3:4b": nonstream}))
    await s1.chat(plan)
    fake = Fake({"qwen3:4b": stream_reply("4")})
    s2 = svc(fake)
    await collect(s2, plan)
    streamed = fake.calls[0]
    assert streamed.pop("stream") is True and seen["plain"].pop("stream") is False
    assert streamed == seen["plain"]                     # same model, messages, think, truncate, shift, options
    assert streamed["truncate"] is False and streamed["shift"] is False and streamed["think"] is False
    await s1.aclose()
    await s2.aclose()


async def test_deltas_then_one_result():
    s = svc(Fake({"qwen3:4b": stream_reply("Two ", "plus two", " is four.")}))
    deltas, results = await collect(s, plan_first([], [], "q"))
    assert deltas == ["Two ", "plus two", " is four."]
    assert len(results) == 1
    r = results[0]
    assert (r.text, r.model, r.fallback_used, r.retried, r.finish_reason) == ("Two plus two is four.", "qwen3:4b",
                                                                              False, False, "stop")
    assert (r.prompt_tokens, r.completion_tokens) == (11, 7)
    await s.aclose()


async def test_length_finish_reason():
    s = svc(Fake({"qwen3:4b": stream_reply("cut", reason="length")}))
    _, (r,) = await collect(s, plan_first([], [], "q"))
    assert r.finish_reason == "length"
    await s.aclose()


async def test_reasoning_is_held_back_and_stripped():
    s = svc(Fake({"qwen3:4b": stream_reply("<thi", "nk>secret plan", "</think>", "\n\nThe", " answer.")}))
    deltas, (r,) = await collect(s, plan_first([], [], "q"))
    assert "".join(deltas) == "The answer." and r.text == "The answer."
    assert all("secret" not in d for d in deltas)
    await s.aclose()


@pytest.mark.parametrize("chunks,expected", [
    (["Hello"], "Hello"), (["  ", " Hi"], "Hi"), (["<think>", "x", "</think>", "ok"], "ok"),
    (["<", "b>bold</b>"], "<b>bold</b>"), (["<think>never closed"], ""), (["<thi"], "<thi"),
    (["<think>a</think><think>b</think> c"], "c"),
])
def test_think_filter(chunks, expected):
    f = _ThinkFilter()
    out = "".join(f.feed(c) for c in chunks) + f.flush()
    assert out == expected


async def test_fallback_before_the_first_delta():
    fake = Fake({"qwen3:4b": raw_stream(b'{"error":"boom"}', status=500), "llama3.2:3b": stream_reply("ok")})
    s = svc(fake)
    deltas, (r,) = await collect(s, plan_first([], [], "q"))
    assert fake.models == ["qwen3:4b", "llama3.2:3b"] and r.fallback_used and deltas == ["ok"]
    await s.aclose()


async def test_model_not_found_falls_back():
    fake = Fake({"qwen3:4b": raw_stream(b'{"error":"model not found"}', status=404),
                 "llama3.2:3b": stream_reply("ok")})
    s = svc(fake)
    _, (r,) = await collect(s, plan_first([], [], "q"))
    assert r.model == "llama3.2:3b"
    await s.aclose()


async def test_both_models_fail_raises_the_fallback_error():
    fake = Fake({"qwen3:4b": raw_stream(b"x", status=500), "llama3.2:3b": raw_stream(b"x", status=404)})
    s = svc(fake)
    with pytest.raises(ModelNotFound):
        await collect(s, plan_first([], [], "q"))
    assert fake.models == ["qwen3:4b", "llama3.2:3b"]                  # never back to the primary
    await s.aclose()


@pytest.mark.parametrize("exc,expected", [(httpx.ConnectError("x"), OllamaUnavailable),
                                          (httpx.ConnectTimeout("x"), OllamaUnavailable),
                                          (httpx.ReadTimeout("x"), OllamaTimeout)])
async def test_unreachable_and_timeouts_never_fall_back(exc, expected):
    fake = Fake({"qwen3:4b": exc, "llama3.2:3b": stream_reply("no")})
    s = svc(fake)
    with pytest.raises(expected):
        await collect(s, plan_first([], [], "q"))
    assert fake.models == ["qwen3:4b"]
    await s.aclose()


async def test_no_fallback_after_text_was_emitted():
    body = delta_line("Partial") + line({"error": "runner crashed"})
    fake = Fake({"qwen3:4b": raw_stream(body), "llama3.2:3b": stream_reply("no")})
    s = svc(fake)
    deltas = []
    with pytest.raises(OllamaError) as ei:
        async for item in s.chat_stream(plan_first([], [], "q")):
            deltas.append(item)
    assert type(ei.value) is OllamaError and deltas == [] and fake.models == ["qwen3:4b"]  # Run 6 (E6): text with no </think> is held back until a normal end; dropped on error/cancel
    await s.aclose()


async def test_stream_without_done_is_a_bad_response():
    fake = Fake({"qwen3:4b": raw_stream(ndjson("half", done=False)), "llama3.2:3b": stream_reply("no")})
    s = svc(fake)
    with pytest.raises(OllamaBadResponse):
        await collect(s, plan_first([], [], "q"))
    assert fake.models == ["qwen3:4b"]                                 # text was emitted: no fallback
    await s.aclose()


@pytest.mark.parametrize("body", [b"not json\n", b"[1,2]\n", line({"message": {"content": 5}, "done": False})])
async def test_malformed_lines_are_bad_responses_and_fall_back_before_text(body):
    fake = Fake({"qwen3:4b": raw_stream(body), "llama3.2:3b": stream_reply("ok")})
    s = svc(fake)
    _, (r,) = await collect(s, plan_first([], [], "q"))
    assert r.fallback_used
    await s.aclose()


async def test_empty_answer_falls_back():
    fake = Fake({"qwen3:4b": raw_stream(ndjson("<think>only reasoning</think>", "  ")),
                 "llama3.2:3b": stream_reply("real")})
    s = svc(fake)
    deltas, (r,) = await collect(s, plan_first([], [], "q"))
    assert deltas == ["real"] and r.text == "real" and r.fallback_used
    await s.aclose()


async def test_reply_cap():
    big = "a" * 60_000
    fake = Fake({"qwen3:4b": raw_stream(ndjson(big, big)), "llama3.2:3b": stream_reply("no")})
    s = svc(fake)
    with pytest.raises(OllamaBadResponse):
        await collect(s, plan_first([], [], "q"))
    await s.aclose()


async def test_overflow_retries_once_on_the_same_model_with_fewer_turns():
    fake = Fake({"qwen3:4b": [lambda r: overflow_response(6011), stream_reply("fits now")],
                 "llama3.2:3b": stream_reply("never")})
    s = svc(fake)
    plan = plan_first([], history(5), "q")
    _, (r,) = await collect(s, plan)
    assert fake.models == ["qwen3:4b", "qwen3:4b"] and r.retried and not r.fallback_used
    assert len(r.plan.history) < len(plan.history)
    first, second = fake.calls
    assert first["messages"][0] == second["messages"][0] and first["messages"][-1] == second["messages"][-1]
    await s.aclose()


async def test_second_overflow_raises_and_never_falls_back():
    fake = Fake({"qwen3:4b": [lambda r: overflow_response(6011), lambda r: overflow_response(5000)],
                 "llama3.2:3b": stream_reply("never")})
    s = svc(fake)
    with pytest.raises(ContextOverflow):
        await collect(s, plan_first([], history(5), "q"))
    assert fake.models == ["qwen3:4b", "qwen3:4b"]
    await s.aclose()


async def test_overflow_without_history_raises_at_once():
    fake = Fake({"qwen3:4b": lambda r: overflow_response(6011), "llama3.2:3b": stream_reply("never")})
    s = svc(fake)
    with pytest.raises(ContextOverflow):
        await collect(s, plan_first([], [], "q"))
    assert fake.models == ["qwen3:4b"]
    await s.aclose()


async def test_non_streaming_chat_is_unchanged():
    """The P0/P1 path still sends stream:false and takes the whole reply (existing tests cover the rest)."""
    fake = Fake({"qwen3:4b": lambda r: httpx.Response(200, json={"message": {"content": "whole"}, "done": True})})
    s = svc(fake)
    r = await s.chat(plan_first([], [], "q"))
    assert r.text == "whole" and fake.calls[0]["stream"] is False
    await s.aclose()


async def test_no_fallback_configured():
    fake = Fake({"qwen3:4b": raw_stream(b"x", status=500)})
    s = svc(fake, fallback_model=None)
    with pytest.raises(OllamaError):
        await collect(s, plan_first([], [], "q"))
    assert fake.models == ["qwen3:4b"]
    await s.aclose()


def test_scripted_helper_still_importable():
    assert callable(scripted(done_line()))
