"""M3: the daemon's backend client — no proxies, no redirects, token only on /voice/*, error bodies reduced
to a code, SSE parsing, token file rules."""
from __future__ import annotations

import json
import os

import httpx
import pytest

from voice.backend_client import TOKEN_HEADER, BackendClient, BackendError, read_token

pytestmark = pytest.mark.anyio
SID = "a" * 32


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Recorder:
    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        p = request.url.path
        if p == "/sessions":
            return httpx.Response(201, json={"session_id": SID})
        if p == "/chat/stream":
            body = (b"event: start\ndata: {\"session_id\":\"" + SID.encode() + b"\",\"turn\":1}\n\n"
                    b"event: delta\ndata: {\"text\":\"Hi\"}\n\n"
                    b"event: done\ndata: {\"response\":\"Hi\"}\n\n")
            return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
        if p.endswith("/cancel"):
            return httpx.Response(200, json={"cancelled": True})
        if p.endswith("/end"):
            return httpx.Response(200, json={"state": "ended", "question": "Q?"})
        if p.endswith("/decision"):
            return httpx.Response(200, json={"saved": True})
        if p == "/voice/status":
            return httpx.Response(200, json={"ok": True})
        if p == "/voice/commands":
            return httpx.Response(200, json={"commands": ["stop_listening", 5]})
        return httpx.Response(404, json={"code": "nope"})


async def exercise(c: BackendClient):
    await c.create_session()
    [e async for e in c.chat_stream(SID, "hello")]
    await c.cancel(SID)
    await c.end(SID)
    await c.decide(SID, False)
    await c.push_status({"state": "standby"})
    return await c.commands(0)


async def test_token_only_on_voice_routes():
    rec = Recorder()
    c = BackendClient("http://127.0.0.1:8001", token="TOKEN-XYZ", transport=httpx.MockTransport(rec))
    assert await exercise(c) == ["stop_listening"]                  # non-strings dropped
    for r in rec.requests:
        has = r.headers.get(TOKEN_HEADER) == "TOKEN-XYZ"
        assert has == r.url.path.startswith("/voice/"), r.url.path
    await c.aclose()


async def test_session_is_created_in_voice_mode():
    """Run 7: the daemon asks for the speakable reply style, and sends nothing else."""
    rec = Recorder()
    c = BackendClient("http://127.0.0.1:8001", token="T", transport=httpx.MockTransport(rec))
    assert await c.create_session() == SID
    (req,) = rec.requests
    assert req.url.path == "/sessions" and json.loads(req.content) == {"mode": "voice"}
    await c.aclose()


async def test_no_proxies_and_no_redirects(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://10.9.9.9:3128")
    monkeypatch.setenv("ALL_PROXY", "http://10.9.9.9:3128")
    c = BackendClient("http://127.0.0.1:8001")
    assert c._client.trust_env is False and c._client.follow_redirects is False
    await c.aclose()

    def redirect(request):
        return httpx.Response(307, headers={"location": "http://example.com/sessions"})
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(redirect))
    with pytest.raises(BackendError) as ei:
        await c.create_session()
    assert ei.value.status == 307
    await c.aclose()


async def test_error_bodies_reduced_to_a_code():
    def boom(request):
        return httpx.Response(409, json={"detail": "SECRET detail /Users/x", "code": "session_busy"})
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(boom))
    with pytest.raises(BackendError) as ei:
        await c.end(SID)
    assert (ei.value.status, ei.value.code) == (409, "session_busy") and "SECRET" not in str(ei.value)

    def weird(request):
        return httpx.Response(500, json={"code": "Drop Table; /etc/passwd"})
    c2 = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(weird))
    with pytest.raises(BackendError) as ei:
        await c2.end(SID)
    assert ei.value.code == "http_500"
    await c.aclose()
    await c2.aclose()


async def test_unreachable_is_a_code():
    def down(request):
        raise httpx.ConnectError("refused")
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(down))
    with pytest.raises(BackendError) as ei:
        await c.create_session()
    assert (ei.value.status, ei.value.code) == (0, "backend_unreachable")
    with pytest.raises(BackendError):
        [e async for e in c.chat_stream(SID, "x")]
    await c.aclose()


async def test_stream_errors():
    def half(request):
        return httpx.Response(200, content=b"event: start\ndata: {}\n\nevent: delta\ndata: {\"text\":\"a\"}\n\n")
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(half))
    with pytest.raises(BackendError) as ei:
        [e async for e in c.chat_stream(SID, "x")]
    assert ei.value.code == "stream_ended"

    def busy(request):
        return httpx.Response(409, json={"code": "session_busy"})
    c2 = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(busy))
    with pytest.raises(BackendError) as ei:
        [e async for e in c2.chat_stream(SID, "x")]
    assert ei.value.code == "session_busy"
    await c.aclose()
    await c2.aclose()


async def test_bad_session_id_refused():
    def odd(request):
        return httpx.Response(201, json={"session_id": "../../etc"})
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(odd))
    with pytest.raises(BackendError):
        await c.create_session()
    await c.aclose()


async def test_decide_needs_a_real_bool():
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(Recorder()))
    with pytest.raises(TypeError):
        await c.decide(SID, "yes")
    await c.aclose()


def test_read_token_rules(tmp_path):
    p = tmp_path / "voice.token"
    p.write_text("abc")
    os.chmod(p, 0o600)
    assert read_token(str(p)) == "abc"
    os.chmod(p, 0o644)
    with pytest.raises(PermissionError):
        read_token(str(p))
    os.chmod(p, 0o600)
    link = tmp_path / "link.token"
    link.symlink_to(p)
    with pytest.raises(OSError):
        read_token(str(link))
    big = tmp_path / "big.token"
    big.write_text("x" * 300)
    os.chmod(big, 0o600)
    with pytest.raises(PermissionError):
        read_token(str(big))


@pytest.mark.parametrize("odd", [" ", " ", "\x85", "  ", "\xe9…\U0001f600"])
@pytest.mark.parametrize("size", [1, 2, 3, 1000])
async def test_stream_keeps_unicode_line_separators_inside_a_reply(odd, size):
    """Run 8 (found by fuzzing): U+2028, U+2029 and U+0085 are text inside JSON, not line ends."""
    text = f"one{odd}two"
    raw = ("event: delta\ndata: " + json.dumps({"text": text}, ensure_ascii=False) + "\n\n"
           "event: done\r\ndata: " + json.dumps({"response": text}, ensure_ascii=False) + "\r\n\r\n").encode()

    def handler(request):
        async def body():
            for i in range(0, len(raw), size):
                yield raw[i:i + size]
        return httpx.Response(200, content=body())
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(handler))
    got = [ev async for ev in c.chat_stream("0" * 32, "x")]
    await c.aclose()
    assert got == [("delta", {"text": text}), ("done", {"response": text})]


@pytest.mark.parametrize("value", ["1", "null", "[]", '"text"', "true"])
async def test_stream_data_that_is_not_an_object_is_a_bad_response(value):
    c = BackendClient("http://127.0.0.1:8001", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=f"event: delta\ndata: {value}\n\n".encode())))
    with pytest.raises(BackendError) as e:
        async for _ in c.chat_stream("0" * 32, "x"):
            raise AssertionError("nothing may be delivered")
    await c.aclose()
    assert e.value.code == "bad_response"
