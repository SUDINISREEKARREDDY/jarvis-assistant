"""Run 9 V1 (exception E8): Ollama's NDJSON stream is split at ``\\n`` only.

httpx's ``aiter_lines`` also splits at U+0085, U+2028 and U+2029 (and at other ``str.splitlines`` separators). These
three are legal, unescaped, inside a JSON string, so a reply holding one was cut in the middle of its JSON and ended as
``ollama_bad_response``. The control half of this file pins that an ordinary stream gives exactly the same lines as before.
"""
from __future__ import annotations

import json
import random

import httpx
import pytest

from backend.context import plan_first
from backend.ollama_service import ChatResult, OllamaBadResponse, OllamaError, OllamaService, _ndjson_lines
from backend.config import Settings
from p1_support import new_session
from stream_support import done_line, ndjson, raw_stream, stream_turn

pytestmark = pytest.mark.anyio

MODEL = "qwen3:4b-instruct-2507-q4_K_M"
SEPARATORS = [" ", " ", "\x85"]


def raw_delta(text: str) -> bytes:
    """One stream line with the text NOT \\u-escaped (``json.dumps`` escapes it by default, which hides the defect)."""
    return (json.dumps({"model": "x", "message": {"role": "assistant", "content": text}, "done": False},
                       ensure_ascii=False) + "\n").encode("utf-8")


def service(body: bytes, chunk: int = 0, **kw) -> OllamaService:
    def behaviour(request: httpx.Request) -> httpx.Response:
        if not chunk:
            return httpx.Response(200, content=body)

        async def parts():
            for i in range(0, len(body), chunk):
                yield body[i:i + chunk]
        return httpx.Response(200, content=parts())
    return OllamaService(Settings(primary_model=MODEL, fallback_model=None, **kw),
                         transport=httpx.MockTransport(behaviour))


async def collect(s: OllamaService):
    items = [i async for i in s.chat_stream(plan_first([], [], "q"))]
    await s.aclose()
    return [i for i in items if isinstance(i, str)], [i for i in items if isinstance(i, ChatResult)]


async def lines_of(body: bytes, chunks):
    async def src():
        for c in chunks:
            yield c
    return [ln async for ln in _ndjson_lines(src())]


# ------------------------------------------------------------------------------------ the defect
@pytest.mark.parametrize("passthrough", [(), (MODEL,)])
@pytest.mark.parametrize("chunk", [0, 1, 7])
@pytest.mark.parametrize("sep", SEPARATORS, ids=["U+2028", "U+2029", "U+0085"])
async def test_reply_with_a_separator_inside_a_delta_arrives_whole(sep, chunk, passthrough):
    body = raw_delta("First" + sep + "second") + raw_delta(sep) + raw_delta(" third.") + done_line()
    deltas, (r,) = await collect(service(body, chunk, stream_passthrough_models=passthrough))
    assert r.text == f"First{sep}second{sep} third." == "".join(deltas)
    assert r.finish_reason == "stop" and (r.prompt_tokens, r.completion_tokens) == (11, 7)


async def test_all_three_in_one_delta_next_to_other_text():
    text = "a b c\x85d caf\xe9 \U0001f600"
    _, (r,) = await collect(service(raw_delta(text) + done_line(), 3))
    assert r.text == text


@pytest.mark.parametrize("sep", SEPARATORS, ids=["U+2028", "U+2029", "U+0085"])
async def test_the_whole_route_answers_and_keeps_the_text(client, fake_ollama, sep):
    fake_ollama.chat_behaviour["qwen3:4b"] = raw_stream(raw_delta("One" + sep + "two.") + done_line())
    sid = await new_session(client)
    r, events = await stream_turn(client, sid)
    assert r.status_code == 200 and events[-1][0] == "done"
    assert events[-1][1]["response"] == "One" + sep + "two."


# ------------------------------------------------------------------------------------ ordinary streams are unchanged
def _chunkings(body: bytes, rng: random.Random):
    yield [body]
    yield [body[i:i + 1] for i in range(len(body))]
    for _ in range(20):
        cuts = sorted(rng.sample(range(1, len(body)), min(6, len(body) - 1)))
        yield [body[a:b] for a, b in zip([0] + cuts, cuts + [len(body)])]


@pytest.mark.parametrize("body", [
    ndjson("Two ", "plus two", " is four."),
    ndjson("caf\xe9 ", "\U0001f600", "हि") + b"\n\n",
    raw_delta("caf\xe9 \U0001f600 हि") + done_line(),
    ndjson("no final newline").rstrip(b"\n"),
    ndjson("Windows", " ends").replace(b"\n", b"\r\n"),
    b"\n\n" + ndjson("blank lines first"),
    raw_delta("bad bytes ").replace(b"bytes", b"\xff\xfe") + done_line(),
])
async def test_ordinary_streams_give_the_same_lines_as_httpx(body):
    for chunks in _chunkings(body, random.Random(91)):
        async def src():
            for c in chunks:
                yield c
        before = [ln async for ln in httpx.Response(200, content=src()).aiter_lines()]
        assert await lines_of(body, chunks) == before


async def test_line_reader_edges():
    assert await lines_of(b"", []) == []
    assert await lines_of(b"", [b""]) == []
    assert await lines_of(b"", [b"a\r", b"\nb"]) == ["a", "b"]           # \r\n split between two chunks
    assert await lines_of(b"", [b"a", b"b", b"\n"]) == ["ab"]
    assert await lines_of(b"", [b"caf\xc3", b"\xa9\n"]) == ["caf\xe9"]   # a character split between two chunks


# ------------------------------------------------------------------------------------ failures stay failures
async def test_a_damaged_line_is_still_a_bad_response():
    with pytest.raises(OllamaBadResponse):
        await collect(service(raw_delta("ok") + b'{"message": {"content": "cut\n' + done_line()))


async def test_an_error_line_and_a_missing_done_are_unchanged():
    with pytest.raises(OllamaError):
        await collect(service(b'{"error": "crashed"}\n'))
    with pytest.raises(OllamaBadResponse):
        await collect(service(raw_delta("no done")))
