"""Run 6 S1 (exception E6): streamed reasoning never reaches a delta.

qwen3:4b on Ollama 0.34.2 writes its reasoning even with ``"think": false``, usually WITHOUT an opening ``<think>``
and ending with a stray ``</think>`` (reproduced live, deliverables/RUN5_REPORT.md §5). The Run 4 filter streamed
that reasoning. These tests pin the fix: text is held back until ``</think>`` or a normal end of the stream, only
what ``strip_reasoning`` keeps is released, held text is dropped on an error or a cancel, and the final reply,
the transcript and the retry/fallback rules are unchanged.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import random

import httpx
import pytest

from backend.config import Settings
from backend.context import plan_first
from backend.ollama_service import (ChatResult, OllamaBadResponse, OllamaError, OllamaService, _ThinkFilter,
                                    strip_reasoning)
from p1_support import new_session
from stream_support import StreamGate, delta_line, line, ndjson, parse_sse, raw_stream, stream_reply, stream_turn

pytestmark = pytest.mark.anyio

REASONING = "Okay, the user is asking about the capital of Australia. Let me recall. It is Canberra, not Sydney."
NO_OPENER = REASONING + "\n</think>\n\nCanberra is the capital of Australia."
OPENER = "<think>\n" + REASONING + "\n</think>\n\nCanberra is the capital of Australia."
ANSWER = "Canberra is the capital of Australia."
REASONING_WORDS = ("Okay", "user", "recall", "Sydney", "think")

# Replies whose shape is "[reasoning]</think>answer" (with or without the opener), plain answers, and
# <think> blocks anywhere: for all of them the joined deltas must equal strip_reasoning EXACTLY.
SHAPES = [
    NO_OPENER, OPENER, "Hello there.", "  Hi  ", "<b>bold</b> and a < b", "<thi", "<think>never closed",
    "reasoning</think>", "reasoning</think>\n\n", "<think>a</think><think>b</think> c", "<THINK>x</THINK>Yes.",
    "plan\n</Think>\n\n<think>more</think> Answer < 5 and </b>.", "x</think>A <think>hidden</think> B.",
    "x</think>Answer then <think>unclosed tail", "x</think>Line one.\n\nLine two.\n", "", "   ", "Just one.\n\n",
]


def run_filter(chunks):
    f = _ThinkFilter()
    out = [f.feed(c) for c in chunks]
    return out, f.flush_chunks()


def splits(text, rng, n=40):
    """Every 1- and 2-cut split of short texts, plus random multi-cut splits."""
    if len(text) <= 40:
        for i in range(len(text) + 1):
            yield [text[:i], text[i:]]
        for i, j in itertools.combinations(range(len(text) + 1), 2):
            yield [text[:i], text[i:j], text[j:]]
    for _ in range(n):
        cuts = sorted(rng.sample(range(len(text) + 1), min(len(text) + 1, rng.randint(1, 12))))
        yield [text[a:b] for a, b in zip([0] + cuts, cuts + [len(text)])]


# ------------------------------------------------------------------------------------------- the filter
@pytest.mark.parametrize("text", SHAPES)
def test_filter_matches_strip_reasoning_for_every_split(text):
    rng = random.Random(6)
    for chunks in splits(text, rng):
        live, tail = run_filter(chunks)
        assert "".join(live) + "".join(tail) == strip_reasoning(text), chunks


@pytest.mark.parametrize("text", [NO_OPENER, OPENER])
def test_reasoning_never_released_for_any_split(text):
    rng = random.Random(7)
    for chunks in splits(text, rng, n=200):
        live, tail = run_filter(chunks)
        released = "".join(live) + "".join(tail)
        assert released == ANSWER
        assert not any(w in released for w in REASONING_WORDS)


def test_no_text_is_released_before_the_closing_tag():
    f = _ThinkFilter()
    for word in REASONING.split(" "):
        assert f.feed(word + " ") == ""
    assert f.feed("\n</th") == "" and f.feed("ink>\n\nCanberra") == "Canberra"
    assert f.feed(" is the capital.") == " is the capital."
    assert f.flush_chunks() == []


def test_plain_text_is_released_only_at_the_end_chunk_by_chunk():
    f = _ThinkFilter()
    assert [f.feed(c) for c in ("Two ", "plus two", " is four.\n")] == ["", "", ""]
    assert f.flush_chunks() == ["Two ", "plus two", " is four."]


def test_trailing_whitespace_and_partial_tags_wait_for_more_text():
    f = _ThinkFilter()
    assert f.feed("r</think>One. ") == "One."
    assert f.feed("<") == ""                         # maybe a tag: held
    assert f.feed("b>two") == " <b>two"
    assert f.feed("\n\n") == ""
    assert f.flush_chunks() == []                    # trailing whitespace dropped, as strip_reasoning does


@pytest.mark.parametrize("text", ["x</think> <think>still reasoning", "x</think>\n<think>a</think>\n<think>more"])
def test_unclosed_reasoning_block_after_the_closing_tag_is_never_released(text):
    assert strip_reasoning(text) == ""
    for chunks in splits(text, random.Random(8)):
        live, tail = run_filter(chunks)
        assert live == [""] * len(chunks) and tail == []


@pytest.mark.parametrize("chunks", [["r</think>One. ", "</think>Two."], ["r</think>One. <", "/think>Two."],
                                    ["r</think>One. </th", "ink>Two."]])
def test_a_later_stray_closing_tag_is_never_released(chunks):
    """Documented limit: text already released before a SECOND stray </think> cannot be recalled (the final
    reply, strip_reasoning, is authoritative); the tag itself and the text still held are never shown."""
    live, tail = run_filter(chunks)
    shown = "".join(live) + "".join(tail)
    assert shown == "One.Two." and "think" not in shown and strip_reasoning("".join(chunks)) == "Two."


def test_held_chars_counts_what_is_held():
    f = _ThinkFilter()
    f.feed("abc")
    assert f.held_chars == 3
    f.feed("</think>  x ")
    assert f.held_chars == 1                         # only the trailing space


# ------------------------------------------------------------------------------------------- the service
class Fake:
    def __init__(self, behaviours):
        self.behaviours, self.calls = behaviours, []

    def __call__(self, request):
        payload = json.loads(request.content)
        self.calls.append(payload)
        b = self.behaviours[payload["model"]]
        return b(request)

    @property
    def models(self):
        return [c["model"] for c in self.calls]


def svc(fake, **kw):
    return OllamaService(Settings(**kw), transport=httpx.MockTransport(fake))


async def collect(service, plan=None):
    items = []
    async for item in service.chat_stream(plan or plan_first([], [], "What is the capital of Australia?")):
        items.append(item)
    assert all(isinstance(i, (str, ChatResult)) for i in items)          # the internal marker never leaks
    deltas = [i for i in items if isinstance(i, str)]
    results = [i for i in items if isinstance(i, ChatResult)]
    return deltas, results


def words(text):
    return [w + " " for w in text.split(" ")]


async def test_no_opener_reasoning_is_never_streamed():
    s = svc(Fake({"qwen3:4b": stream_reply(*words(NO_OPENER))}))
    deltas, (r,) = await collect(s)
    assert "".join(deltas) == ANSWER == r.text == strip_reasoning(NO_OPENER)
    assert not any(w in d for d in deltas for w in REASONING_WORDS)
    assert len(deltas) >= 2                                              # the answer itself still streams
    await s.aclose()


async def test_opener_present_reasoning_is_never_streamed():
    s = svc(Fake({"qwen3:4b": stream_reply(*words(OPENER))}))
    deltas, (r,) = await collect(s)
    assert "".join(deltas) == ANSWER == r.text
    assert not any(w in d for d in deltas for w in REASONING_WORDS)
    await s.aclose()


async def test_no_reasoning_streams_at_the_end_with_the_same_text():
    s = svc(Fake({"qwen3:4b": stream_reply("Two ", "plus two", " is four.")}))
    deltas, (r,) = await collect(s)
    assert deltas == ["Two ", "plus two", " is four."] and r.text == "Two plus two is four."
    await s.aclose()


@pytest.mark.parametrize("chunks", [
    ["Reasoning here.\n</", "think>\n\nCanberra."], ["Reasoning here.\n<", "/th", "ink", ">Canberra."],
    ["Reasoning here.\n</think", ">", "\n", "\n", "Can", "berra."], ["<thi", "nk>Reasoning here.</thi", "nk>Canberra."],
])
async def test_closing_tag_split_across_chunks(chunks):
    s = svc(Fake({"qwen3:4b": stream_reply(*chunks)}))
    deltas, (r,) = await collect(s)
    assert "".join(deltas) == "Canberra." == r.text
    assert not any("Reasoning" in d or "<" in d or ">" in d for d in deltas)
    await s.aclose()


async def test_empty_answer_after_no_opener_reasoning_is_a_bad_response_with_nothing_shown():
    fake = Fake({"qwen3:4b": stream_reply(REASONING, "\n</think>\n\n"), "llama3.2:3b": stream_reply("never")})
    s = svc(fake)
    deltas = []
    with pytest.raises(OllamaBadResponse):
        async for item in s.chat_stream(plan_first([], [], "q")):
            deltas.append(item)
    # the Run 4 rule is unchanged: no-opener text counted as started, so no fallback; and nothing was shown
    assert deltas == [] and fake.models == ["qwen3:4b"]
    await s.aclose()


async def test_error_during_reasoning_drops_the_held_text_and_keeps_the_fallback_rule():
    body = delta_line(REASONING) + line({"error": "runner crashed"})
    fake = Fake({"qwen3:4b": raw_stream(body), "llama3.2:3b": stream_reply("never")})
    s = svc(fake)
    deltas = []
    with pytest.raises(OllamaError):
        async for item in s.chat_stream(plan_first([], [], "q")):
            deltas.append(item)
    assert deltas == [] and fake.models == ["qwen3:4b"]
    await s.aclose()


async def test_error_after_the_answer_started_keeps_the_released_text():
    body = delta_line("Reasoning.</think>Partial answer, ") + line({"error": "runner crashed"})
    s = svc(Fake({"qwen3:4b": raw_stream(body), "llama3.2:3b": stream_reply("never")}))
    deltas = []
    with pytest.raises(OllamaError):
        async for item in s.chat_stream(plan_first([], [], "q")):
            deltas.append(item)
    assert deltas == ["Partial answer,"]
    await s.aclose()


async def test_held_reasoning_counts_towards_the_reply_cap():
    big = "a" * 60_000
    fake = Fake({"qwen3:4b": raw_stream(ndjson(big, big, "</think>ok")), "llama3.2:3b": stream_reply("never")})
    s = svc(fake)
    with pytest.raises(OllamaBadResponse):
        await collect(s)
    assert fake.models == ["qwen3:4b"]
    await s.aclose()


async def test_payload_is_unchanged_think_false():
    fake = Fake({"qwen3:4b": stream_reply(*words(NO_OPENER))})
    s = svc(fake)
    await collect(s)
    p = fake.calls[0]
    assert p["think"] is False and p["stream"] is True and set(p) == {"model", "messages", "stream", "think",
                                                                      "truncate", "shift", "options"}
    await s.aclose()


async def test_non_streaming_chat_still_strips_the_same_way():
    fake = Fake({"qwen3:4b": lambda r: httpx.Response(200, json={"message": {"content": NO_OPENER}, "done": True})})
    s = svc(fake)
    r = await s.chat(plan_first([], [], "q"))
    assert r.text == ANSWER and fake.calls[0]["stream"] is False
    await s.aclose()


# ------------------------------------------------------------------------------------------- the route
async def test_route_done_and_transcript_are_identical_to_the_non_streamed_reply(client, fake_ollama):
    fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply(*words(NO_OPENER))
    sid = await new_session(client)
    _, events = await stream_turn(client, sid, "What is the capital of Australia?")
    kinds = [e for e, _ in events]
    assert kinds[0] == "start" and kinds[-1] == "done" and kinds.count("delta") >= 2
    shown = "".join(d["text"] for e, d in events if e == "delta")
    done = events[-1][1]
    assert shown == done["response"] == strip_reasoning(NO_OPENER) == ANSWER
    assert not any(w in json.dumps(d) for e, d in events if e == "delta" for w in REASONING_WORDS)
    v = (await client.get(f"/sessions/{sid}")).json()
    assert v["messages"][1]["content"] == ANSWER


async def test_route_cancel_during_the_held_back_phase(client, fake_ollama):
    gate = StreamGate(first=("Okay, the user is asking about tea. ", "Let me think. "),
                      rest=("</think>\n\nTea is a drink.",))
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    task = asyncio.create_task(client.post("/chat/stream", json={"message": "tea?", "session_id": sid}))
    await gate.mid.wait()
    r = await client.post(f"/sessions/{sid}/cancel")
    assert r.json()["cancelled"] is True
    body = (await task).text
    events = parse_sse(body)
    assert [e for e, _ in events] == ["start", "cancelled"]
    assert "Okay" not in body and "think" not in body and "drink" not in body
    assert gate.closed and not gate.finished
    v = (await client.get(f"/sessions/{sid}")).json()
    assert v["turns"] == 0 and fake_ollama.models_called == ["qwen3:4b"]


async def test_route_cancel_after_the_answer_started(client, fake_ollama):
    gate = StreamGate(first=("Reasoning.</think>Spoken part. ",), rest=("Never spoken.",))
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    sid = await new_session(client)
    task = asyncio.create_task(client.post("/chat/stream", json={"message": "q", "session_id": sid}))
    await gate.mid.wait()
    await client.post(f"/sessions/{sid}/cancel")
    events = parse_sse((await task).text)
    assert [e for e, _ in events] == ["start", "delta", "cancelled"] and events[1][1]["text"] == "Spoken part."
