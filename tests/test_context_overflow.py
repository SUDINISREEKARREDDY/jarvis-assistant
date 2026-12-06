"""S9: Ollama payload keys, overflow classification, the single retry, fallback limits (design §8.5–8.7)."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import httpx
import pytest

from backend.config import Settings
from backend.context import (NUM_CTX, PROMPT_BUDGET, RESPONSE_RESERVE, OverflowInfo, PromptPlan, Turn,
                             plan_first)
from backend.ollama_service import (MAX_REPLY_CHARS, ChatResult, ContextOverflow, OllamaBadResponse,
                                    OllamaError, OllamaService, classify_overflow)
from tests.p1_support import (V2_OVERFLOW_BODY_LLAMA, V2_OVERFLOW_BODY_QWEN, V2_OVERFLOW_STATUS,
                              V3_BODY, chat_response, overflow_body_text, overflow_response, scripted)

pytestmark = pytest.mark.anyio

P, F = "qwen3:4b", "llama3.2:3b"


@asynccontextmanager
async def service(fake, **overrides):
    s = OllamaService(Settings(**overrides), transport=httpx.MockTransport(fake))
    try:
        yield s
    finally:
        await s.aclose()


def turn(i: int) -> Turn:
    """A turn with an estimate of exactly 200 tokens (92 + 92 + 2 * 8)."""
    t = Turn(f"{i:03d}" + "u" * 273, f"{i:03d}" + "a" * 273, False)
    assert t.est == 200
    return t


def worked_example_plan() -> PromptPlan:
    """§8.7: fixed_est 438, 12 turns of 200 each, total 2838."""
    candidates = tuple(turn(i) for i in range(12))          # newest first
    plan = PromptPlan("SYSTEM with memories", "current message " * 10, tuple(reversed(candidates)),
                      candidates, 438)
    assert plan.total_est == 2838
    return plan


def both(fake, behaviour):
    fake.chat_behaviour = {P: behaviour, F: behaviour}


def history_turns(call) -> int:
    return (len(call["messages"]) - 2) // 2


# ------------------------------------------------------------------ the V2 body
def test_fixture_builder_reproduces_the_exact_v2_bodies():
    assert overflow_body_text(6011, 4096) == V2_OVERFLOW_BODY_QWEN
    assert overflow_body_text(6026, 4096) == V2_OVERFLOW_BODY_LLAMA


@pytest.mark.parametrize("raw,tokens", [(V2_OVERFLOW_BODY_QWEN, 6011), (V2_OVERFLOW_BODY_LLAMA, 6026)])
def test_classify_exact_v2_body(raw, tokens):
    info = classify_overflow(V2_OVERFLOW_STATUS, json.loads(raw))
    assert info == OverflowInfo(tokens, NUM_CTX)


@pytest.mark.parametrize("status,body", [
    (500, {"error": "internal detail /Users/secret/path model 'x' not found"}),   # P0 fake body
    (400, json.loads(V3_BODY)),                     # truncate omitted: different error path
    (500, json.loads(V2_OVERFLOW_BODY_QWEN)),       # right body, wrong status
    (404, json.loads(V2_OVERFLOW_BODY_QWEN)),
    (400, None),                                    # body was not JSON
    (400, "text"),
    (400, {"error": "not json {"}),
    (400, {"error": json.dumps({"error": {"type": "other_error", "n_prompt_tokens": 5}})}),
    (400, {"error": json.dumps({"error": "exceed_context_size_error"})}),
    (400, {"error": json.dumps(["exceed_context_size_error"])}),
    (400, {"error": {"type": "exceed_context_size_error"}}),   # a dict, not the measured string
    (400, {"message": "exceed_context_size_error"}),
])
def test_anything_else_is_not_an_overflow(status, body):
    assert classify_overflow(status, body) is None


@pytest.mark.parametrize("tokens,ctx,expected", [
    (6011, 4096, OverflowInfo(6011, 4096)),
    (10_000_000, 4096, OverflowInfo(10_000_000, 4096)),
    (10_000_001, 4096, OverflowInfo(None, 4096)),      # insane count ignored
    (0, 4096, OverflowInfo(None, 4096)),
    (-5, 4096, OverflowInfo(None, 4096)),
    ("6011", 4096, OverflowInfo(None, 4096)),
    (True, 4096, OverflowInfo(None, 4096)),
    (6011, 8192, OverflowInfo(None, None)),            # a different context limit: counts ignored
    (6011, "4096", OverflowInfo(None, None)),
])
def test_count_sanity(tokens, ctx, expected):
    body = {"error": json.dumps({"error": {"type": "exceed_context_size_error",
                                           "n_prompt_tokens": tokens, "n_ctx": ctx}})}
    assert classify_overflow(400, body) == expected


def test_missing_n_ctx_keeps_a_sane_count():
    body = {"error": json.dumps({"error": {"type": "exceed_context_size_error", "n_prompt_tokens": 5000}})}
    assert classify_overflow(400, body) == OverflowInfo(5000, None)


# ------------------------------------------------------------------ payload
async def test_every_payload_carries_the_new_keys(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), chat_response("ok")))
    async with service(fake_ollama) as s:
        await s.chat(worked_example_plan())
    assert len(fake_ollama.calls) == 2
    for call in fake_ollama.calls:
        assert call["stream"] is False and call["think"] is False
        assert call["truncate"] is False and call["shift"] is False
        assert call["options"] == {"num_ctx": 4096, "num_predict": 1024}
    assert RESPONSE_RESERVE == 1024 and NUM_CTX == 4096


async def test_p0_shape_messages_unchanged_without_history(fake_ollama):
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "Hi"))
    (call,) = fake_ollama.calls
    from backend.ollama_service import SYSTEM_PROMPT
    assert call["messages"] == [{"role": "system", "content": SYSTEM_PROMPT},
                                {"role": "user", "content": "Hi"}]
    assert isinstance(r, ChatResult) and r.text == "Hello from qwen" and r.model == P
    assert r.fallback_used is False and r.retried is False and r.finish_reason == "stop"
    assert r.prompt_tokens is None and r.completion_tokens is None


# ------------------------------------------------------------------ retry
async def test_retry_matches_the_worked_example(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), chat_response("fits", prompt_eval_count=2100,
                                                                      eval_count=12)))
    plan = worked_example_plan()
    async with service(fake_ollama) as s:
        r = await s.chat(plan)
    assert fake_ollama.models_called == [P, P]
    first, second = fake_ollama.calls
    assert history_turns(first) == 12
    assert history_turns(second) == 5                       # k = 1.898, room 1112-1113, 5 turns fit
    assert r.retried is True and r.text == "fits" and r.model == P and r.fallback_used is False
    assert r.prompt_tokens == 2100 and r.completion_tokens == 12
    assert len(r.plan.history) == 5
    # the kept turns are the newest ones, oldest -> newest
    assert r.plan.history == plan.history[-5:]


async def test_retry_always_has_strictly_fewer_turns(fake_ollama):
    # Small plan: 3 turns (600) + fixed 50. Even with k = 1.25 the room (2305) would still fit
    # all 3 turns, so only the "strictly fewer turns" rule makes the retry drop one.
    candidates = tuple(turn(i) for i in range(3))
    plan = PromptPlan("S", "c", tuple(reversed(candidates)), candidates, 50)
    both(fake_ollama, scripted(overflow_response(651), chat_response("ok")))
    async with service(fake_ollama) as s:
        r = await s.chat(plan)
    first, second = fake_ollama.calls
    assert history_turns(first) == 3
    assert history_turns(second) == 2
    assert r.plan.history == plan.history[-2:]


@pytest.mark.parametrize("body", [
    overflow_body_text(6011, 8192),                       # wrong context limit: counts ignored
    overflow_body_text(10_000_001, 4096),                 # insane count
    json.dumps({"error": json.dumps({"error": {"type": "exceed_context_size_error"}})}),   # no counts
])
async def test_no_usable_counts_means_retry_without_history(fake_ollama, body):
    both(fake_ollama, scripted(httpx.Response(400, content=body.encode()), chat_response("ok")))
    async with service(fake_ollama) as s:
        r = await s.chat(worked_example_plan())
    assert history_turns(fake_ollama.calls[1]) == 0
    assert r.retried is True and r.plan.history == ()


async def test_second_overflow_is_422_on_the_same_model(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), overflow_response(3500)))
    async with service(fake_ollama) as s:
        with pytest.raises(ContextOverflow) as exc:
            await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, P]
    assert exc.value.status_code == 422 and exc.value.code == "context_overflow"
    assert exc.value.fallback_eligible is False


async def test_no_history_means_one_call_then_422(fake_ollama):
    both(fake_ollama, scripted(overflow_response(5000)))
    async with service(fake_ollama) as s:
        with pytest.raises(ContextOverflow):
            await s.chat(plan_first((), (), "x " * 4000))
    assert fake_ollama.models_called == [P]


async def test_overflow_without_fallback_configured(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), overflow_response(4000)))
    async with service(fake_ollama, fallback_model=None) as s:
        with pytest.raises(ContextOverflow):
            await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, P]


# ------------------------------------------------------------------ fallback paths (≤ 3 calls)
async def test_primary_error_then_fallback_overflow_then_fallback_retry(fake_ollama):
    both(fake_ollama, scripted(httpx.Response(500, json={"error": "boom"}), overflow_response(4310),
                               chat_response("from fallback")))
    async with service(fake_ollama) as s:
        r = await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, F, F]
    assert [history_turns(c) for c in fake_ollama.calls] == [12, 12, 5]
    assert r.model == F and r.fallback_used is True and r.retried is True


async def test_primary_error_fallback_overflow_twice_is_422(fake_ollama):
    both(fake_ollama, scripted(httpx.Response(500, json={"error": "boom"}), overflow_response(4310),
                               overflow_response(4000)))
    async with service(fake_ollama) as s:
        with pytest.raises(ContextOverflow):
            await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, F, F]


async def test_primary_overflow_retry_error_then_reduced_fallback_overflow_is_422(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), httpx.Response(500, json={"error": "boom"}),
                               overflow_response(4000)))
    async with service(fake_ollama) as s:
        with pytest.raises(ContextOverflow):
            await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, P, F]
    assert [history_turns(c) for c in fake_ollama.calls] == [12, 5, 5]   # fallback keeps the reduced plan


async def test_primary_overflow_retry_error_then_reduced_fallback_succeeds(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), httpx.Response(500, json={"error": "boom"}),
                               chat_response("ok")))
    async with service(fake_ollama) as s:
        r = await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, P, F]
    assert r.model == F and r.retried is True and len(r.plan.history) == 5


async def test_fallback_error_after_retry_is_raised_never_back_to_primary(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), httpx.Response(500, json={"error": "a"}),
                               httpx.Response(500, json={"error": "b"})))
    async with service(fake_ollama) as s:
        with pytest.raises(OllamaError) as exc:
            await s.chat(worked_example_plan())
    assert fake_ollama.models_called == [P, P, F]
    assert exc.value.code == "ollama_error"


async def test_overflow_never_switches_to_the_fallback(fake_ollama):
    both(fake_ollama, scripted(overflow_response(5000)))
    async with service(fake_ollama) as s:
        with pytest.raises(ContextOverflow):
            await s.chat(plan_first((), (), "hello"))
    assert F not in fake_ollama.models_called


async def test_system_prompt_and_current_message_identical_across_attempts(fake_ollama):
    both(fake_ollama, scripted(overflow_response(4310), httpx.Response(500, json={"error": "x"}),
                               chat_response("ok")))
    plan = worked_example_plan()
    async with service(fake_ollama) as s:
        await s.chat(plan)
    systems = {json.dumps(c["messages"][0]) for c in fake_ollama.calls}
    currents = {json.dumps(c["messages"][-1]) for c in fake_ollama.calls}
    assert systems == {json.dumps({"role": "system", "content": plan.system})}
    assert currents == {json.dumps({"role": "user", "content": plan.current})}


# ------------------------------------------------------------------ reply handling
@pytest.mark.parametrize("done_reason,expected", [("length", "length"), ("stop", "stop"),
                                                  ("load", "stop"), (None, "stop")])
async def test_finish_reason(fake_ollama, done_reason, expected):
    def behaviour(request):
        body = {"message": {"role": "assistant", "content": "hi"}}
        if done_reason is not None:
            body["done_reason"] = done_reason
        return httpx.Response(200, json=body)
    fake_ollama.chat_behaviour[P] = behaviour
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "x"))
    assert r.finish_reason == expected


@pytest.mark.parametrize("bad", [-1, "12", 1.5, True, None])
async def test_bad_counts_become_none(fake_ollama, bad):
    fake_ollama.chat_behaviour[P] = lambda req: httpx.Response(
        200, json={"message": {"content": "hi"}, "prompt_eval_count": bad, "eval_count": bad})
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "x"))
    assert r.prompt_tokens is None and r.completion_tokens is None


async def test_reply_over_limit_is_bad_response_and_falls_back(fake_ollama):
    fake_ollama.chat_behaviour[P] = "a" * (MAX_REPLY_CHARS + 1)
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "x"))
    assert r.model == F and fake_ollama.models_called == [P, F]


async def test_reply_over_limit_on_both_models(fake_ollama):
    both(fake_ollama, "a" * (MAX_REPLY_CHARS + 1))
    async with service(fake_ollama) as s:
        with pytest.raises(OllamaBadResponse):
            await s.chat(plan_first((), (), "x"))


async def test_reply_at_limit_is_accepted(fake_ollama):
    fake_ollama.chat_behaviour[P] = "<think>" + "r" * 50 + "</think>" + "a" * MAX_REPLY_CHARS
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "x"))
    assert len(r.text) == MAX_REPLY_CHARS and r.model == P


async def test_unclassified_400_follows_the_normal_error_path(fake_ollama):
    fake_ollama.chat_behaviour[P] = lambda req: httpx.Response(400, content=V3_BODY.encode())
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "x"))
    assert fake_ollama.models_called == [P, F] and r.model == F


async def test_repeat_limit_500_seen_at_s8_is_an_ordinary_error(fake_ollama):
    fake_ollama.chat_behaviour[P] = lambda req: httpx.Response(
        500, json={"error": "prediction aborted, token repeat limit reached"})
    async with service(fake_ollama) as s:
        r = await s.chat(plan_first((), (), "x"))
    assert fake_ollama.models_called == [P, F] and r.model == F


# ------------------------------------------------------------------ over HTTP
async def test_overflow_over_http_is_422_with_exact_text(make_client, fake_ollama):
    both(fake_ollama, scripted(overflow_response(9000)))
    async with make_client() as c:
        r = await c.post("/chat", json={"message": "too long"})
    assert r.status_code == 422
    assert r.json() == {"detail": "This message plus your saved memories is too long for the model's "
                                  "context. Shorten the message or remove some memories.",
                        "code": "context_overflow", "request_id": r.headers["x-request-id"]}
    assert fake_ollama.models_called == [P]


async def test_overflow_logs_counts_not_text(make_client, fake_ollama, jarvis_logs):
    both(fake_ollama, scripted(overflow_response(9000)))
    marker = "zebra-marker-81723"
    async with make_client() as c:
        await c.post("/chat", json={"message": f"{marker} " * 3})
    assert "prompt_tokens=9000" in jarvis_logs.text
    assert marker not in jarvis_logs.text


def test_budget_constant_unchanged():
    assert PROMPT_BUDGET == 2944
