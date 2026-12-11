"""Run 8 U1 (exception E7): stream models known not to reason as they write.

``JARVIS_STREAM_PASSTHROUGH_MODELS`` lists models measured not to write reasoning (Run 7: qwen3:4b-instruct-2507,
llama3.2:3b). For a listed model ``_ThinkFilter`` starts in its "after ``</think>``" state, so the answer streams
as it arrives; ``<think>…</think>`` blocks are still removed and a trailing partial tag is still held. Every model
that is NOT listed keeps the Run 6 (E6) hold-back exactly (fail closed). The final ``done`` reply, the transcript,
the payload and the retry/fallback rules are unchanged. The E6 tests (test_reasoning_stream.py) are untouched.
"""
from __future__ import annotations

import asyncio
import random

import httpx
import pytest

from backend.config import MAX_PASSTHROUGH_MODELS, ConfigError, Settings, load_settings
from backend.context import plan_first
from backend.ollama_service import (OllamaBadResponse, OllamaError, OllamaService, _ThinkFilter, strip_reasoning)
from p1_support import new_session
from stream_support import StreamGate, delta_line, line, parse_sse, raw_stream, stream_reply, stream_turn
from test_reasoning_stream import (ANSWER, NO_OPENER, OPENER, REASONING, REASONING_WORDS, Fake, collect, splits,
                                   words)

pytestmark = pytest.mark.anyio

INSTRUCT = "qwen3:4b-instruct-2507-q4_K_M"

# Replies WITHOUT reasoning before a stray </think>: for a pass-through filter the joined deltas must equal
# strip_reasoning exactly, for every split.
PASS_SHAPES = [
    "Hello there.", "  Hi  ", "<b>bold</b> and a < b", "<thi", "<think>never closed", "<think>a</think><think>b</think> c",
    "<THINK>x</THINK>Yes.", "A <think>hidden</think> B.", "Answer then <think>unclosed tail", "Line one.\n\nLine two.\n",
    "", "   ", "Just one.\n\n", OPENER, "<think>\n</think>\n\nCanberra.", "Sure. Two plus two is four. Anything else?",
    "a<think>b</think>c<think>d</think>e", "\n\n<think>r</think>  ok  ", "5 < 6 and 7 > 3", "</b></i> fine",
]


def run(chunks, passthrough):
    f = _ThinkFilter(passthrough=passthrough)
    out = [f.feed(c) for c in chunks]
    return out, f.flush_chunks()


# ------------------------------------------------------------------------------------------- the filter
@pytest.mark.parametrize("text", PASS_SHAPES)
def test_passthrough_filter_matches_strip_reasoning_for_every_split(text):
    rng = random.Random(81)
    for chunks in splits(text, rng):
        live, tail = run(chunks, True)
        assert "".join(live) + "".join(tail) == strip_reasoning(text), chunks


def test_passthrough_releases_text_as_it_arrives():
    f = _ThinkFilter(passthrough=True)
    assert [f.feed(c) for c in ("Two ", "plus two", " is four.", " Done.\n")] == ["Two", " plus two", " is four.",
                                                                                   " Done."]
    assert f.flush_chunks() == []


def test_default_filter_is_the_e6_hold_back():
    assert [_ThinkFilter().feed(c) for c in ("Two ", "plus two")] == ["", ""]
    assert [_ThinkFilter(passthrough=False).feed(c) for c in ("Two ", "plus two")] == ["", ""]
    # only the boolean True switches pass-through on (a truthy string or a model name never does)
    assert _ThinkFilter(passthrough="yes").feed("Two ") == ""          # type: ignore[arg-type]
    assert _ThinkFilter(passthrough=1).feed("Two ") == ""              # type: ignore[arg-type]


@pytest.mark.parametrize("chunks", [["<thi", "nk>hidden</think>Shown."], ["<", "think>hid", "den</th", "ink>Shown."],
                                    ["  <THINK>", "hidden", "</THINK>", " Shown."]])
def test_passthrough_still_removes_a_leading_think_block_split_anywhere(chunks):
    live, tail = run(chunks, True)
    shown = "".join(live) + "".join(tail)
    assert shown == "Shown." and "hidden" not in shown and "<" not in shown


@pytest.mark.parametrize("chunks", [["Answer. <", "think>hidden</think> More."],
                                    ["Answer. </thi", "nk>Rest."], ["Answer. <t", "hink>never closed"]])
def test_passthrough_holds_a_trailing_partial_tag(chunks):
    f = _ThinkFilter(passthrough=True)
    first = f.feed(chunks[0])
    assert first == "Answer." and "<" not in first                    # the partial tag is held, not shown


def test_passthrough_stray_closing_tag_is_never_shown_and_drops_what_is_held():
    """A listed model that unexpectedly writes reasoning and a stray </think>: the documented E7 risk. The text
    before the tag was already shown (it cannot be recalled), the tag itself is never shown, and the final reply
    (strip_reasoning) keeps only what follows the tag."""
    text = "Let me think about this.</think>\n\nCanberra."
    for chunks in splits(text, random.Random(82)):
        live, tail = run(chunks, True)
        shown = "".join(live) + "".join(tail)
        assert "think>" not in shown and "</" not in shown, chunks
        assert shown.endswith("Canberra.")
    assert strip_reasoning(text) == "Canberra."


def test_passthrough_unclosed_leading_block_is_never_shown():
    for text in ("<think>still reasoning", "  <think>a</think>\n<think>more"):
        for chunks in splits(text, random.Random(83)):
            live, tail = run(chunks, True)
            assert "".join(live) + "".join(tail) == "" == strip_reasoning(text)


@pytest.mark.parametrize("text", [NO_OPENER, OPENER, "plan</think>Yes.", "a\nb\nc</THINK>ok"])
def test_unlisted_reasoning_model_never_streams_before_the_closing_tag_for_any_split(text):
    rng = random.Random(84)
    close = text.lower().index("</think>")
    for chunks in splits(text, rng, n=200):
        f = _ThinkFilter()
        fed, shown = 0, ""
        for c in chunks:
            out = f.feed(c)
            fed += len(c)
            if fed < close + len("</think>"):
                assert out == "", chunks                               # nothing before the tag is complete
            shown += out
        shown += "".join(f.flush_chunks())
        assert shown == strip_reasoning(text)
        assert not any(w in shown for w in REASONING_WORDS if w not in strip_reasoning(text))


def test_passthrough_held_chars():
    f = _ThinkFilter(passthrough=True)
    assert f.feed("Hi ") == "Hi" and f.held_chars == 1
    assert f.feed("<thi") == "" and f.held_chars == 5


# ------------------------------------------------------------------------------------------- the setting
def test_setting_default_is_empty():
    assert Settings().stream_passthrough_models == ()
    assert load_settings({}).stream_passthrough_models == ()


@pytest.mark.parametrize("raw", ["", "   ", "\t"])
def test_setting_blank_is_empty(raw):
    assert load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": raw}).stream_passthrough_models == ()


def test_setting_parses_names_and_strips_spaces():
    s = load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": f" {INSTRUCT} ,llama3.2:3b"})
    assert s.stream_passthrough_models == (INSTRUCT, "llama3.2:3b")


@pytest.mark.parametrize("raw", ["a,,b", "a,", ",a", "bad name", "x;rm -rf", "-lead", "a b,c", "é", "a" * 129,
                                 "qwen3:4b,QWEN3:4b\x00", "../etc"])
def test_setting_rejects_bad_names(raw):
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": raw})


@pytest.mark.parametrize("raw", ["a,a", "llama3.2:3b, llama3.2:3b"])
def test_setting_rejects_duplicates(raw):
    with pytest.raises(ConfigError, match="more than once"):           # the specific message, from load_settings
        load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": raw})


def test_setting_rejects_too_many():
    names = ",".join(f"m{i}" for i in range(MAX_PASSTHROUGH_MODELS + 1))
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": names})
    ok = ",".join(f"m{i}" for i in range(MAX_PASSTHROUGH_MODELS))
    assert len(load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": ok}).stream_passthrough_models) == 16


@pytest.mark.parametrize("bad", [["llama3.2:3b"], ("a", "a"), ("bad name",), "llama3.2:3b", (1,)])
def test_settings_object_validates_the_field(bad):
    with pytest.raises(ConfigError):
        Settings(stream_passthrough_models=bad)


def test_setting_does_not_change_other_defaults():
    a, b = Settings(), load_settings({"JARVIS_STREAM_PASSTHROUGH_MODELS": INSTRUCT})
    assert (a.primary_model, a.fallback_model) == ("qwen3:4b", "llama3.2:3b")
    assert (b.primary_model, b.fallback_model) == (a.primary_model, a.fallback_model)


# ------------------------------------------------------------------------------------------- the service
def svc(fake, **kw):
    return OllamaService(Settings(**kw), transport=httpx.MockTransport(fake))


async def test_listed_model_streams_each_delta_as_it_arrives():
    s = svc(Fake({"qwen3:4b": stream_reply("Canberra ", "is the capital. ", "It is in the ACT.")}),
            stream_passthrough_models=("qwen3:4b",))
    deltas, (r,) = await collect(s)
    assert deltas == ["Canberra", " is the capital.", " It is in the ACT."]
    assert "".join(deltas) == r.text == "Canberra is the capital. It is in the ACT."
    await s.aclose()


async def test_unlisted_model_keeps_the_hold_back():
    s = svc(Fake({"qwen3:4b": stream_reply("Canberra ", "is the capital. ", "It is in the ACT.")}),
            stream_passthrough_models=(INSTRUCT, "llama3.2:3b"))
    deltas, (r,) = await collect(s)
    assert deltas == ["Canberra ", "is the capital. ", "It is in the ACT."]      # released together at the end
    assert r.text == "Canberra is the capital. It is in the ACT."
    await s.aclose()


async def first_delta_before_the_end(s, gate):
    """Consume the stream in ONE task while the fake model is paused mid-reply. Returns the first delta that
    arrived before the model was allowed to finish (None if nothing came), and every item."""
    items, before = [], []
    got_one = asyncio.Event()

    async def consume():
        async for item in s.chat_stream(plan_first([], [], "q")):
            items.append(item)
            if not gate.release.is_set():
                before.append(item)
            got_one.set()

    task = asyncio.create_task(consume())
    await gate.mid.wait()
    try:
        await asyncio.wait_for(got_one.wait(), timeout=0.5)
    except asyncio.TimeoutError:
        pass
    gate.release.set()
    await asyncio.wait_for(task, timeout=10)
    return (before[0] if before else None), items


async def test_listed_model_first_sentence_arrives_while_the_model_is_still_writing():
    gate = StreamGate(first=("The capital is Canberra. ",), rest=("It is in the ACT.",))
    s = svc(Fake({INSTRUCT: gate}), primary_model=INSTRUCT, fallback_model=None,
            stream_passthrough_models=(INSTRUCT,))
    got, items = await first_delta_before_the_end(s, gate)
    assert got == "The capital is Canberra."
    assert items[-1].text == "The capital is Canberra. It is in the ACT."
    await s.aclose()


async def test_unlisted_model_sends_nothing_while_the_model_is_still_writing():
    gate = StreamGate(first=("The capital is Canberra. ",), rest=("It is in the ACT.",))
    s = svc(Fake({INSTRUCT: gate}), primary_model=INSTRUCT, fallback_model=None,
            stream_passthrough_models=("llama3.2:3b",))
    got, items = await first_delta_before_the_end(s, gate)
    assert got is None
    assert "".join(i for i in items if isinstance(i, str)) == items[-1].text
    await s.aclose()


async def test_unlisted_reasoning_model_streams_nothing_before_the_closing_tag():
    gate = StreamGate(first=("Okay, the user asks. Let me recall. ",), rest=("</think>\n\nCanberra.",))
    s = svc(Fake({"qwen3:4b": gate}), stream_passthrough_models=(INSTRUCT, "llama3.2:3b"))
    got, items = await first_delta_before_the_end(s, gate)
    assert got is None
    assert [i for i in items if isinstance(i, str)] == ["Canberra."] and items[-1].text == "Canberra."
    await s.aclose()


@pytest.mark.parametrize("listed,model,expected", [
    (("llama3.2",), "llama3.2:latest", True), (("llama3.2:latest",), "llama3.2", True),
    (("qwen3:4b",), INSTRUCT, False), ((INSTRUCT,), "qwen3:4b", False), (("qwen3",), "qwen3:4b", False),
    (("QWEN3:4b",), "qwen3:4b", False), ((), "qwen3:4b", False),
])
def test_matching_is_exact_after_the_latest_tag_rule(listed, model, expected):
    s = OllamaService(Settings(stream_passthrough_models=listed))
    assert s._passthrough(model) is expected


async def test_listed_fallback_streams_after_the_unlisted_primary_fails_before_text():
    fake = Fake({"qwen3:4b": raw_stream(b"", status=500), "llama3.2:3b": stream_reply("Hello ", "from llama.")})
    s = svc(fake, stream_passthrough_models=("llama3.2:3b",))
    deltas, (r,) = await collect(s)
    assert fake.models == ["qwen3:4b", "llama3.2:3b"] and r.fallback_used is True
    assert deltas == ["Hello", " from llama."] and r.text == "Hello from llama."
    await s.aclose()


@pytest.mark.parametrize("listed", [(), ("qwen3:4b",)])
async def test_fallback_rules_are_unchanged_by_passthrough(listed):
    # an error before any text -> fallback; an error after text started -> no fallback (Run 4 rule)
    early = Fake({"qwen3:4b": raw_stream(line({"error": "boom"})), "llama3.2:3b": stream_reply("Fine.")})
    s = svc(early, stream_passthrough_models=listed)
    deltas, (r,) = await collect(s)
    assert early.models == ["qwen3:4b", "llama3.2:3b"] and r.text == "Fine."
    await s.aclose()
    late = Fake({"qwen3:4b": raw_stream(delta_line("Partial. ") + line({"error": "boom"})),
                 "llama3.2:3b": stream_reply("never")})
    s = svc(late, stream_passthrough_models=listed)
    with pytest.raises(OllamaError):
        await collect(s)
    assert late.models == ["qwen3:4b"]
    await s.aclose()


async def test_passthrough_reply_cap_still_applies():
    big = "a " * 30_000
    fake = Fake({"qwen3:4b": stream_reply(big, big)})
    s = svc(fake, stream_passthrough_models=("qwen3:4b",))
    with pytest.raises(OllamaBadResponse):
        await collect(s)
    await s.aclose()


async def test_passthrough_payload_is_unchanged():
    fake_a, fake_b = Fake({"qwen3:4b": stream_reply("Hi.")}), Fake({"qwen3:4b": stream_reply("Hi.")})
    for fake, listed in ((fake_a, ()), (fake_b, ("qwen3:4b",))):
        s = svc(fake, stream_passthrough_models=listed)
        await collect(s)
        await s.aclose()
    assert fake_a.calls == fake_b.calls


@pytest.mark.parametrize("text", [ANSWER, OPENER, NO_OPENER, "Hello <think>x</think> there.", "  Padded.  \n"])
async def test_final_reply_is_identical_with_and_without_passthrough(text):
    results = []
    for listed in ((), ("qwen3:4b",)):
        s = svc(Fake({"qwen3:4b": stream_reply(*words(text))}), stream_passthrough_models=listed)
        _, (r,) = await collect(s)
        results.append((r.text, r.model, r.fallback_used, r.finish_reason, r.prompt_tokens, r.completion_tokens))
        await s.aclose()
    assert results[0] == results[1] and results[0][0] == strip_reasoning(text)


# ------------------------------------------------------------------------------------------- the route
@pytest.mark.parametrize("text", [ANSWER + " It is in the ACT.", OPENER, "Hi <think>x</think> there."])
async def test_route_done_and_transcript_identical_with_and_without_passthrough(make_client, fake_ollama, text):
    seen = []
    for listed in ((), ("qwen3:4b",)):
        fake_ollama.chat_behaviour["qwen3:4b"] = stream_reply(*words(text))
        async with make_client(stream_passthrough_models=listed) as client:
            sid = await new_session(client)
            _, events = await stream_turn(client, sid, "What is the capital of Australia?")
            assert events[0][0] == "start" and events[-1][0] == "done"
            shown = "".join(d["text"] for e, d in events if e == "delta")
            done = events[-1][1]
            v = (await client.get(f"/sessions/{sid}")).json()
            seen.append((done["response"], v["messages"][1]["content"], shown))
    assert seen[0][:2] == seen[1][:2] and seen[0][0] == strip_reasoning(text)
    assert seen[1][2] == seen[1][0]                         # pass-through: the live text equals the done reply
    if not text.startswith("Hi"):
        assert seen[0][2] == seen[0][0]
    else:
        # pre-existing E6 limit (unlisted model, NOT changed by E7): for "text <think>…</think> text" the hold-back
        # treats everything before the first </think> as reasoning, so the live view drops "Hi"; the done reply
        # and the transcript (strip_reasoning) are authoritative and keep it.
        assert seen[0][2] == "there."


async def test_route_listed_model_delta_arrives_before_the_model_finishes(make_client, fake_ollama):
    gate = StreamGate(first=("Tea is a drink. ",), rest=("It is made from leaves.",))
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    async with make_client(stream_passthrough_models=("qwen3:4b",)) as client:
        sid = await new_session(client)
        task = asyncio.create_task(client.post("/chat/stream", json={"message": "tea?", "session_id": sid}))
        await gate.mid.wait()
        r = await client.post(f"/sessions/{sid}/cancel")
        assert r.json()["cancelled"] is True
        events = parse_sse((await task).text)
    # the first sentence had already been sent when the turn was cancelled mid-reply
    assert [e for e, _ in events] == ["start", "delta", "cancelled"] and events[1][1]["text"] == "Tea is a drink."


async def test_route_unlisted_reasoning_model_cancel_shows_nothing(make_client, fake_ollama):
    gate = StreamGate(first=("Okay, the user is asking about tea. ",), rest=("</think>\n\nTea is a drink.",))
    fake_ollama.chat_behaviour["qwen3:4b"] = gate
    async with make_client(stream_passthrough_models=(INSTRUCT, "llama3.2:3b")) as client:
        sid = await new_session(client)
        task = asyncio.create_task(client.post("/chat/stream", json={"message": "tea?", "session_id": sid}))
        await gate.mid.wait()
        await client.post(f"/sessions/{sid}/cancel")
        body = (await task).text
    assert [e for e, _ in parse_sse(body)] == ["start", "cancelled"] and "Okay" not in body

